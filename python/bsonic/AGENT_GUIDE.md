# bsonic usage guide

bsonic is a typed, async MongoDB ODM for Python with a Rust core. This guide is the compact
reference for writing applications with it, for developers and AI agents alike. It ships inside
the package, so it always matches the installed version:

```bash
bsonic guide            # this guide (or: python -m bsonic guide), also `bsonic guide usage`
bsonic guide --list     # the pages that ship with the package, one line each
bsonic ensure-indexes myapp.models --plan   # the indexes the models declare: --plan, create, --verify
```

The guides, the reference, the skill for applications and the map of the docs ship in the package
too, and `bsonic guide <page>` prints any of them (`bsonic guide patterns`, `bsonic guide errors`);
`bsonic guide <page>#<section>` prints one section of a page (the anchor of its heading, as the
links of the pages give it). Where this guide names a page, that is the command. Read, for real
applications: `bsonic guide web-applications` (FastAPI and GraphQL), `bsonic guide patterns` (soft
deletes, job queues, tenants, counters), `bsonic guide constraints-and-concurrency` (unique values,
versions, idempotency), `bsonic guide deployment` (pool, timeouts, TLS, a production checklist) and
`bsonic guide moving-from-another-odm`. Section 18 holds the recipes of a web application (FastAPI,
soft delete, versions from a client, filters and pages from query parameters, a job claim, GridFS,
GraphQL, tests), enough to build one from this guide alone. `bsonic guide skill` prints the rules
for an application's own repository, and `bsonic guide llms` the map in the llms.txt format.

Contents. Read section 1 first; then print only the sections a task needs, each with its own
command (`bsonic guide usage#4-queries-and-paths`), rather than the whole guide:

| Section | `bsonic guide usage#...` |
| --- | --- |
| 1. Rules of thumb | `1-rules-of-thumb` |
| 2. A complete program | `2-a-complete-program` |
| 3. Modeling: fields, validators and hooks, references, polymorphic models, indexes, pydantic models | `3-modeling` (or one part: `references-between-models`, `indexes-and-shard-keys`, `pydantic-models`) |
| 4. Queries and paths: conditions, text search and places, update actions | `4-queries-and-paths` |
| 5. Reading, and a default client | `5-reading` |
| 6. Writing | `6-writing` |
| 7. Unique values and versions | `7-unique-values-and-versions` |
| 8. Batches | `8-batches` |
| 9. Transactions and sessions | `9-transactions-and-sessions` |
| 10. Aggregations | `10-aggregations` |
| 11. Change streams | `11-change-streams` |
| 12. Collections of dicts, and files (GridFS) | `12-collections-of-dicts` |
| 13. Read preference and concerns | `13-read-preference-and-concerns` |
| 14. Configuration | `14-configuration` |
| 15. Errors | `15-errors` |
| 16. Observability | `16-observability` |
| 17. Testing | `17-testing` |
| 18. Recipes of a web application: soft delete, filters and pages, GridFS, an audit log, FastAPI, GraphQL | `18-recipes-a-web-application` (or one: `fastapi-the-client-and-tests-that-need-no-server`, `graphql-tasks-with-their-projects-one-query-for-all-of-the-projects`) |
| 19. Limits of this release | `19-limits-of-this-release` |

## 1. Rules of thumb

1. **Create one `bsonic.Client` per process and share it.** It holds the connection pool. Create
   it after `fork()` (a forked child creates its own) and close it at shutdown (`async with
   client:` or `await client.close()`). Creating it sends nothing; the first operation waits up to
   `server_selection_timeout` (30 s) for a server.
2. **Declare models, and reach them through the client.** `User.create(client, ...)`,
   `User.get(client, id)`, `User.get_or_raise(client, id)`, `User.find(client, ...)`,
   `User.find_one(client, ...)` (`find(...).first()`) and `User.aggregate(client)`, or `client.model(User)` (a `bsonic.Repository[User]`) for every
   typed operation, deletes by id included (section 5 has a table of which is where). Collect an
   aggregate's queries in a `bsonic.Repository[User]` subclass rather than scattering raw calls.
   Instances a repository read or wrote write themselves: `await user.save()`,
   `await user.increment(User.visits)`, `await user.delete()`, or through a session or client given
   first (`await user.save(session)`, also `put`, `update`, `delete`, `refresh`). The client is optional in model
   calls: without it they use the innermost `with bsonic.use(client):` block, else
   `bsonic.set_default_client(client)` (section 5, "A default client"). Pass it explicitly where
   an application has several clients.
3. **Pick the write that states the intent.** `create()` never overwrites (`DocumentAlreadyExistsError`),
   `save()` sends what changed and checks the version, `update()` applies atomic actions without
   a read, `put()` replaces the whole document, `delete()` removes it. Prefer `update()` with
   actions (`User.visits.increment()`) to read-modify-write.
4. **Let bsonic keep invariants.** `field(unique=True)` (with `client.ensure_indexes()`),
   `bsonic.version()` for concurrent edits, `created_at()`/`updated_at()`, field constraints
   (`min_length`, `ge`, `pattern`, ...), `immutable=True`, and `@bsonic.validator` for rules
   across fields. Update actions carry guards that keep bounded fields in bounds on the server.
5. **Values never become operators.** Typed paths check each value by its field and compare with
   `$eq`; a dict from a request body (`{"$ne": None}`) is refused, never run. With collections of
   dicts, wrap user input in `{"$eq": value}` (filters) or `{"$literal": value}` (aggregation
   expressions). Paths an API client picks go through `bsonic.path(User, name, allow=(...))`.
   Raw MongoDB is marked: `bsonic.raw_filter()`, `raw_update()`, `raw_pipeline()`.
6. **Transactions for writes that must happen together.** `async with client.transaction() as
   tx:` registers model writes and retries them without running your code twice;
   `client.run_transaction(function)` runs a function of a session (reads and writes) and retries
   it. Both need a replica set or a sharded cluster.
7. **Catch specific errors.** `DocumentNotFoundError`, `DocumentAlreadyExistsError`,
   `UniqueConstraintError`, `VersionConflictError`, `ConditionalCheckFailedError`,
   `TransactionCanceledError`, `ValidationError` (`.errors`), `InvalidCursorError` (a cursor from a
   request that `after()` refuses: answer 400), and `WriteOutcomeUnknownError` for a
   write that may have been applied: never repeat an increment blindly after it.
8. **Paginate with keyset cursors** (`query.page_size(50).page()`, then `.after(page.cursor)`;
   `query.pages()` loops over the pages), not `skip()`. `all()` reads every document: use it for
   bounded results only.
9. **Never log document contents.** bsonic's events, spans, metrics and error messages carry no
   document values, filter values or server messages; errors hold values in attributes
   (`UniqueConstraintError.value`, `FieldError.value`) for code that needs them.
10. **Test with the pytest plugin** (`pytest_plugins = ["bsonic.testing.pytest"]` in the root
    `conftest.py`, `bsonic_use = true` and `bsonic_index_modules = ["myapp.models"]` in the pytest
    configuration): every test gets a fresh in-memory MongoDB, answering as MongoDB 7.0 or 8.0 does
    (errors included), with the models' indexes ensured and model calls needing no client. What it
    does not implement it refuses with `UnsupportedFeatureError`: run those tests against a server
    (`--bsonic-uri` or `BSONIC_TEST_URI`, a database each test finds as new). Write no fixtures for
    clients or databases, and call nothing "to make sure the collection exists".
11. **Porting code from another ODM: these differ without an error** (each has its fix and a
    checked example in the moving guide, "Traps that change data or results without an error"):
    a `Ref` never equals the instance it refers to, and models compare field by field (an id-based `__eq__` and
    `__hash__` go in a base class, at the cost of equal-by-id for stale copies); `model_dump_json()`
    gives a `Ref` as its id, never the nested document; a content hash over "every field but
    these" changes when a field is added (`include=` the fields); indexes exist only after
    `client.ensure_indexes()` (and `verify_indexes()` at start-up checks it ran); saving never
    cascades, so save each changed instance, in `client.transaction()` when they must change
    together (saving the document that holds a reference loses the changes made to the document it
    refers to); `join()` looks up targets a `repository=` class's `find()` hides (soft deletes), so
    put its condition in the join (`Owner.archived == False`).

## 2. A complete program

<!-- check: script -->
```python
import asyncio
from datetime import datetime

import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1)
    visits: Attr[int] = field(default=0, ge=0)
    tags: Attr[set[str]] = field(default_factory=set)
    address: Attr[Address | None] = field(default=None)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


async def main(client: bsonic.Client) -> None:
    await client.ensure_indexes(User)  # creates the unique index on email; drops nothing

    ada = await User.create(client, email="Ada@Example.com", name="Ada", address=Address(city="London"))
    await ada.update(User.visits.increment(), User.tags.add({"admin"}))  # atomic; ada is refreshed
    ada.name = "Ada Lovelace"
    await ada.save()  # {"$set": {"name": ...}}, only if nobody wrote ada since (version)

    try:
        await User.create(client, email="ada@example.com", name="Imposter")
    except bsonic.UniqueConstraintError as error:
        print(f"{error.field} is taken")  # email is taken

    found = await User.find(client, User.address.city == "London").sort(User.name).first()
    assert found is not None and found.visits == 1 and found.tags == {"admin"}


async def run() -> None:
    # The database is the connection string's (/app), or Client(default_database="app").
    async with bsonic.Client("mongodb://localhost:27017/app") as client:
        await main(client)


asyncio.run(run())  # or, without a server: async with bsonic.testing.memory_client() as client
```

## 3. Modeling

### Fields

A model is a class with `collection=`; fields are annotated `Attr[T]` and declared with
`field()`. `bsonic.Document` classes are embedded documents (no collection, no id).

| Annotation | Stored as |
| --- | --- |
| `str`, `bool`, `bytes` | string, boolean, binary (subtype 0) |
| `int` | 32- or 64-bit integer (larger integers: `Decimal` or `str`) |
| `float`, `Decimal` | double, decimal128 |
| `datetime` | UTC datetime, to the millisecond; naive datetimes are refused |
| `date`, `timedelta` | UTC datetime at midnight, 64-bit integer of milliseconds |
| `UUID`, `bsonic.ObjectId` | binary (subtype 4), ObjectId |
| `bsonic.Binary(data, subtype)` | binary of that subtype, read back with it (`field(subtype=5, max_length=16)` constrains it; pydantic: `bsonic.BinaryOptions(...)`) |
| `Enum` of `str`/`int`/`bool` values, `Literal[...]` | the value |
| `list[T]`, `tuple[T, ...]`, `set[T]`, `frozenset[T]` | array (list and tuple fields take lists and tuples; set fields take any of the four) |
| `dict[str, T]` | document (keys may not be empty, start with `$` or contain `.`) |
| a `bsonic.Document` class, a pydantic `BaseModel` | embedded document |
| `bsonic.Ref[Customer]` (lists, `\| None`) | the referenced document's id, in the type of its id (see References) |
| `bsonic.Ref[Post] \| bsonic.Ref[Photo]` (lists, `\| None`) | `{"model": "Post", "id": ...}`: a reference to one of several models; `refers_to(Post)` filters by model |
| `X \| None`, `X \| Y` | either (members must be different BSON types; unions of documents need a discriminator: a field each declares as a `Literal` of its own value, inferred when there is one, else `discriminator=`; pydantic: or `Discriminator(function)` with `Tag`ged members, called by bsonic with each stored document as a dict, and with what a write of an instance or an update action stores, which is refused when it would read back as another member (an update action of a part of a member is refused: set the member whole), and by pydantic with a member's instance (or a dict of input) when a model is built: the function handles both) |
| `Any`, `bsonic.JsonValue` | any BSON value |
| `datetime` as epoch milliseconds (an int64, as other programs store `Date.now()`) | `codec=bsonic.EpochMillisCodec()` (exact: refuses sub-millisecond and naive values, so take "now" from `bsonic.EpochMillisCodec.now()`; conditions compare milliseconds; no TTL index) |
| other types | a codec (`bsonic.Codec` subclass): declared once per type with `__bsonic_codec__ = MyCodec()` on a class you own, or `bsonic.register_codec(Cls, MyCodec())` (as the application starts, before the models) for one you do not; then every field of it (any depth), condition, update, `raw_filter()`, `client.collection(...)` call and pipeline uses it. `field(codec=)` for one field only (it wins). A codec never sees `None` but on a field of `Any` or `object`: a field that defaults to `None` is `Attr[X | None]` (pydantic: `X | None = None`), and `X = None` is refused when the class is created |

| `field()` option | Meaning |
| --- | --- |
| `default=`, `default_factory=` | Value when none is given, and when a stored document lacks the key (mutable defaults are copied). A factory of one parameter gets a dict of the validated values of the earlier fields (`default_factory=lambda values: values["start"] + timedelta(days=1)`), as pydantic's; refused with more required parameters |
| `stored_name=`, `read_names=` | The stored key, and older keys read after a rename |
| `min_length`, `max_length`, `pattern`, `ge`, `gt`, `le`, `lt` | Constraints, checked on construction, assignment and in update actions |
| `validators=(f, ...)` | `value -> value` callables that check (raise `ValueError`) or normalize |
| `unique=True`, `index=True` | Indexes on the field |
| `immutable=True` | Cannot change once stored |
| `secret=True`, `repr=False` | Kept out of `repr()` (secret values also out of the reprs of conditions, updates and queries; a secret field, or a document that holds one, cannot sort pages or be a `bsonic.path()` target) |
| `codec=`, `discriminator=`, `description=` | A codec; which `Literal` field tells a union of documents apart (or a function that returns the class of a stored document, given it as a dict); documentation |
| `chosen_by=("layout", {"grid": Grid, "stack": Stack})` | A union of documents whose member another field of the same document chooses (declared before it: a `Literal`, an enum, or an `int` or a `str` whose values are the mapping's keys; pydantic: `Annotated[Grid \| Stack, bsonic.ChosenBy(...)]` at the top of the annotation, with any `\| None` inside it): nothing more is stored, writes refuse a member the field does not choose, and an update sets both, or one alone guarded by the stored field |

- Defaults go in `field(default=...)` (type checkers refuse a bare `= 0`). A field without a
  default is required; `X | None` makes `None` a value, not a default. A default of `None` needs
  `X | None` (pydantic too: `n: int = None` is refused when the class is created).
- Every model has an id, stored as `_id`: the field `id`, a new `ObjectId` by default. Redeclare it
  for another type: `id: Attr[str] = bsonic.id_field()` (required), or
  `id: Attr[UUID] = bsonic.id_field(default_factory=uuid4)`. Or make another field the id:
  `sku: Attr[str] = bsonic.id_field()` or `field(stored_name="_id")` (`Annotated[..., bsonic.Id()]`
  on pydantic models); `get()`, conditions (`Product.sku == x` sends `_id`) and writes follow it, the
  model has no `id` (`AttributeError`), and a field named `id` is an ordinary one
  (`id: Attr[str] = field(unique=True)` next to `internal_id: Attr[ObjectId] = field(stored_name="_id",
  default_factory=ObjectId)`). One id per model; it takes no `unique=`/`index=`.
- Automatic fields: `bsonic.created_at()` (set by `create()`; `put()` and `save()` keep what the
  instance holds), `bsonic.updated_at()` (set on every write; both take
  `codec=bsonic.EpochMillisCodec()` to store epoch milliseconds),
  `bsonic.version()` (`Attr[str]`, a token every write replaces: optimistic locking),
  `bsonic.ttl()` (the datetime that expires the document; `bsonic.ttl(default=None)` with
  `Attr[datetime | None]` for documents that may never expire). Reading one before the first
  write raises `FieldNotLoadedError` (an `AttributeError`).
- `ValidationError.errors` lists every problem as `FieldError(path, message, value)`, on every
  `ValidationError` (an `InvalidDocumentError` or a `DocumentTooLargeError` lists the one it names,
  at `"__model__"` when it is the whole document's); messages never quote values.
- Class attributes that are not fields are `ClassVar[...]`; other instance attributes need a slot
  (`__slots__ = ("_cache",)`). Field names cannot start with `_` or be a method of the model
  (`save`, `find`, `copy`, ...).

### Validators, hooks and shapes

<!-- check-setup-file: scripts/guide_setups/agent_guide.txt -->
<!-- check -->
```python
class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[datetime]
    ends: Attr[datetime]

    @bsonic.validator  # after the fields, on construction and validate()
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")

    @bsonic.before_save  # also after_save, before_update, after_update, before_delete, after_delete (sync or async)
    @bsonic.before_update  # stacked: runs for each event (not with validator or upgrade)
    def check(self) -> None: ...

    @bsonic.after_load  # sync; every instance built from a stored document
    def loaded(self) -> None: ...

    @bsonic.upgrade  # runs only for documents that fail to read; returns the document fixed
    @classmethod
    def old_shape(cls, document: dict[str, Any]) -> dict[str, Any]:
        return document
```

- Reads keep keys no field declares (`bsonic.undeclared(instance)`), unless the class keyword
  `undeclared="forbid"` makes such documents fail to read.
- `store_none=False` (class keyword; `field(store_none=...)`, pydantic `Annotated[..., bsonic.StoreNone(False)]`)
  leaves the key of an optional field out of stored documents while it is `None`: `save()` and
  `X.field.set(None)` `$unset` it, reads give `None`, and `== None` still matches. The field needs
  `None` as its default (refused when the class is made otherwise); the unique index of an optional
  field already ignores missing keys.
- Reads do not run validators; `validate_reads=True` (a class keyword) validates each document
  read, for collections other programs write too.
- `class X(bsonic.Model, collection=..., repository=XRepository)`: `client.model(X)`, `X.find()`, `X.get()`,
  `X.create()` and instances build that `Repository` subclass (inherited by subclasses of the model;
  type checkers still infer `Repository[X]`: `cast("XRepository", client.model(X))`). The repository
  is written before the model, so it names it as a string: `class XRepository(bsonic.Repository["X"])`.
  Such a class cannot tell its model from the string: build it with `XRepository(client, X)`, or take
  it from `client.model(X)` with the `cast` above (`XRepository(client)` alone raises `TypeError`).
  Override `find()` and `get(self, id, /, **shard_key)` for a soft delete (section 18).
- `on_decode_error="skip"` (class keyword, or `query.on_decode_error(...)`) leaves out documents
  that do not fit, with a `document.skipped` event; `"raise"` (default) raises
  `DocumentDecodeError`; a function returns a replacement or `None`. It applies to the reads of
  queries and aggregations (`first()`, `one()`, `all()`, iteration, `page()`, `pages()`) and `batch_get()`;
  `get()`, `refresh()` and writes that return a document always raise (writes after they were
  applied).

### Stored properties and what changed

<!-- check-setup
article = await Article.create(client, title="Hello")
-->
<!-- check -->
```python
class Article(bsonic.Model, collection="articles"):
    title: Attr[str]

    @bsonic.stored(unique=True)  # also index=True, stored_name="..."; pydantic: under @computed_field
    def slug(self) -> str:  # the return annotation is its type
        return self.title.lower().replace(" ", "-")


await Article.find(client, Article.slug == "hello").one()  # Article.slug: Attr[str]
bsonic.changed(article)  # frozenset of the fields save() would write ("title", "slug")
```

- Every write computes a stored property and stores it; reads never assign the stored value (the
  property computes it again). `save()` writes it when its value changed; `put()` rewrites it.
- `update()` of an instance computes it from the values its `set()`/`unset()` actions give the
  fields it reads, in the same atomic write; other actions on those fields are refused. Writes
  that do not hold the document (`update()` by id, `update_many()`, `find_one_and_update()`,
  `get_or_create()`) are refused for such a model. `only()` refuses it; `project()` reads it.
- `bsonic.changed(instance)`: the fields `save()` would send (all fields of a new instance; the
  fields bsonic stamps left out). In `before_save` what will be written, in `after_save` what
  was written, empty in update hooks.
- `repo.without_hooks()` / `repo.without_hooks("name", ...)`: a repository whose writes of instances
  skip every `before_*`/`after_*` hook (or those named; for backfills and imports); validators,
  automatic fields, checks and errors still apply, `after_load` still runs. In batches and
  transactions: `with batch.without_hooks():` / `with tx.without_hooks():` around the writes.
- Hooks of the client, for cross-cutting work (auditing, cache eviction, outbox writes, metrics):
  `@client.hook("after_save", User)` (a model and its subclasses) or `@client.hook("after_delete")`
  (every model) on a function `(instance, context: bsonic.HookContext)`, sync or async (`after_load`
  sync). They run after the model's own hooks, at the same points, in every repository of that
  client, for writes of instances only: a write by id or filter (`users.delete(user_id)`,
  `delete_many()`) and the documents a delete rule deletes or changes run none, so an audit log
  deletes the instance, `await (await users.get_or_raise(user_id)).delete()` (the recipe in section
  18, "An audit log"). `context` has `operation` (`"create"`, `"put"`, `"save"`, `"update"`, `"delete"`,
  `"load"`), `model`, `client` and `session` (write in the same transaction with
  `(context.session or context.client).model(Event)`; it is the session of `session.model()`
  writes, as in `session.run_transaction()`, and `None` in `client.transaction()` blocks and batch
  writers, whose `after_*` hooks run after the commit, outside the transaction: section 18, "An
  audit log"). `client.hook(point, User, fn)` returns a
  function that removes it; `without_hooks("fn")` skips it by its function's name or `name=`.

### References between models

<!-- check-setup
ada = await Customer.create(client, name="Ada")
ada_id = ada.id
urgent = await Tag.create(client, name="urgent")
-->
<!-- check -->
```python
class Order(bsonic.Model, collection="orders"):
    customer: Attr[bsonic.Ref[Customer]] = field(index=True)  # stores the customer's id
    tags: Attr[list[bsonic.Ref[Tag]]] = field(default_factory=list)


order = await Order.create(
    client, customer=bsonic.Ref(ada), tags=[bsonic.Ref(urgent)]
)  # or bsonic.Ref(Customer, ada_id)
customer = await order.customer.fetch()  # Customer | None, one read when asked
order.customer.id  # the id (typed Any); order.customer.key is the stored _id of any target
orders = await Order.find(client, Order.customer == ada).all()  # conditions take an instance, ref or id
await bsonic.fetch_refs(orders, Order.tags)  # one read for all their tags
orders[0].tags[0].value  # what was fetched, no I/O (None: deleted)
loaded = await Order.find(client).fetch(Order.customer, Order.tags).all()  # loaded with the read
name = loaded[0].customer.value.name if loaded[0].customer.value else None  # typed: Customer | None
adas = await (
    Order.find(client).join(Order.customer, Customer.name == "Ada").fetch(Order.tags).all()
)  # filter by the customer; join() loads only Order.customer, fetch() the other references
```

- A reference loads only when asked, and the query that reads asks best: `.fetch(Order.customer,
  Order.lines.product)` loads the paths (one `$in` per target model per batch; `first()`/`one()`
  one aggregate), then `order.customer.value` is the `Customer` (no cast). References of references:
  `.fetch(Order.customer, through=(Customer.region,))` (one more `find` per model and level, never a
  `$lookup`; `fetch_refs(orders, Order.customer, through=...)` too). `bsonic.ref_paths(Order)` lists
  every path and level (`.fetch(*refs.paths, through=refs.through)`): a port's first step from an
  ODM that loaded every reference, not the end state. `Order.customer.name`
  is no path: filter with `.join(Order.customer, Customer.name == "Ada")` (one aggregate, typed
  results, the joined reference loaded: `fetch()` the others in the same query, or reading their
  `.value` raises `RefNotFetchedError`; sort and pages by `Order`'s fields only). For instances read
  before: `fetch()` one, `fetch_refs()` many (list endpoints, GraphQL DataLoaders: never `fetch()`
  in a loop). `lookup(Order.customer, into=...)` in aggregations (groups, sorts by the target's
  fields). Saves never cascade: save each instance; `Client(..., unsaved_refs="raise")` (or
  `"warn"`) refuses a `create()`/`put()`/`save()` that leaves a fetched reference's instance with
  unsaved changes (not `update()`, which writes its actions only), which
  finds the saves a cascading ODM made (tests and staging; off by default, no cost).
- Deletes follow a reference only by a delete rule on the field that refers:
  `field(on_delete="cascade")` (`"nullify"` for `Ref[M] | None`, `"pull"` for lists, `"deny"`;
  `bsonic.OnDelete(...)` in pydantic `Annotated`), with `index=True`. Every delete of the referenced
  model (`delete()`, `delete_many()`, `find(...).delete()`, `tx.delete()`) applies them in one
  transaction (a replica set; `atomic=False` on a standalone server); batches refuse them
  (`rules=False` opts out). `"deny"` raises `bsonic.ReferencedError`, and so do cascades that would
  delete more than 10,000 documents (nothing is deleted): a delete meant to take more says
  `max_cascade=50_000` or `max_cascade=None`. Import the models' modules at
  start-up (`bsonic.import_models("app.models")`), or a process that never imported a referring
  model skips its rule.
- A cascade deletes (and `"nullify"`/`"pull"` change) the referring documents by filter: their
  hooks do not run, the model's or the client's (no `after_delete`, no audit entry), unless the
  rule says `hooks=True` (`field(on_delete="cascade", hooks=True)`), which reads those documents
  whole to run them: keep it for rules that reach few documents. The GridFS files they own go with
  them when the field says so, `field(owns_files="attachments")`: section 12, "Files (GridFS)".
- `fetch()` reads through the client passed, else what read the holder, else the default client;
  a dangling reference fetches `None`. `ref.value` without a fetch raises `RefNotFetchedError`.
- Fields also take the instance or the id at run time (`Order(customer=ada)`), checked against the
  target's id type; type checkers take a `Ref`. Pydantic: `customer: bsonic.Ref[Customer]`, dumped as
  the id. A stored document of the target is not an id and is refused (an old export that embedded
  the customer: take its `_id` first, `bsonic guide web-applications#with-references`).
- GraphQL (Strawberry): `strawberry.auto` fails on a `Ref` or an `ObjectId` field with Strawberry's
  own decorator; `bsonic.strawberry.type(model=Order)` / `input(model=...)` (`uv add
  'bsonic[strawberry]'`) make them an `ID`, and
  `bsonic.strawberry.ref_loader(functools.partial(bsonic.strawberry.from_pydantic, CustomerType))`
  is the DataLoader of the objects (one query per model for a request: never `fetch()` in a resolver).
  `type(model=Order, refs={"customer": CustomerType})` makes `customer: strawberry.auto` the
  `CustomerType` (`CustomerType!` for a required reference, an error naming the model (and an ObjectId id) when its
  document is gone; nullable for an optional one; a list leaves deleted targets out), resolved through a `ref_loader()`
  kept in the request's context (`context_value={}`; FastAPI's router gives one). Without `refs=`
  it is the `ID`. Convert with `bsonic.strawberry.from_pydantic(CustomerType, customer)` and
  `bsonic.strawberry.to_pydantic(given, Customer)`, which every type checker types (none sees the
  methods the decorators add: calls of `CustomerType.from_pydantic()` need ignore marks).
  `to_pydantic()` of an object made by `from_pydantic(stored)` returns `stored` with
  the changed fields assigned (then `save()` updates it; frozen fields refused as assignment
  refuses them); of a never-stored instance, a new one.

### Polymorphic models

<!-- check -->
```python
class Payment(bsonic.Model, collection="payments", type_attribute="kind"):  # default "_type"
    amount: Attr[Decimal]


class Card(Payment, entity="card"):
    last4: Attr[str]
```

Subclasses share the collection; reads return the class the stored entity names, and a
subclass's repository sees only its own entities. `abstract=True` on the base refuses documents
of unknown entities. A subclass cannot name another collection (`class Draft(Article,
collection="drafts")` is refused): the same fields in a second collection are an abstract base
(`class ArticleBase(bsonic.Model, abstract=True)`) with a concrete model of each collection
deriving from it, which inherits fields, validators, hooks, indexes and `repository=`; a `Draft` is
then not an `Article`, so `Ref[Article]` and its delete rules never meet it.

### Indexes and shard keys

<!-- check -->
```python
class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    org_id: Attr[bsonic.ObjectId]  # number_per_org and newest_first start with it
    number: Attr[int]
    handle: Attr[str | None] = field(default=None, unique=True)  # unique among documents that have one
    expires_at: Attr[datetime | None] = bsonic.ttl(default=None)

    number_per_org = bsonic.Index("org_id", "number", unique=True)
    newest_first = bsonic.Index("org_id", bsonic.desc("number"))
    positive = bsonic.Index("number", partial_filter=bsonic.F("number") > 0)
```

- `await client.ensure_indexes(Member, ...)` creates missing indexes, adopts equal ones under
  other names, never drops, and raises `IndexConflictError` before changing anything when an
  index of the same name differs (`modify=True` changes a TTL or `hidden` in place). Run it as a
  deployment step. `client.plan_indexes(...)` reports what it would do, and
  `client.verify_indexes(...)` (start-up check) raises `MissingIndexError` for a missing unique or
  TTL index (any index with `strict=True`). With no models both take
  every model defined so far (`module="myapp.models"` limits it). They warn (`bsonic.IndexWarning`,
  `report.warnings`) about indexes that start with the id or that another index starts with;
  remove them, or `Index(..., allow="redundant")` / `allow="id_prefix"` keeps one.
- An index is named as MongoDB names it, from its keys (`org_id_1_number_1`, `location_2dsphere`,
  `title_text_body_text`), never from the class attribute, unless `name=` gives one; the
  attribute names it in Python (`query.hint(Member.number_per_org)`).
- Index rules (64 per collection, one hashed key, TTL on one field, allowed partial filter
  operators) are checked when the class is created. Text keys `bsonic.text("title")` (on `str` or
  `list[str]` fields, one text index per collection, `weights={"title": 10}`, `default_language=`,
  `language_override=`; a model field stored at the override, `language` by default, must be a
  `Literal` of MongoDB's languages, with `store_none=False` if optional) and 2dsphere keys `bsonic.geosphere("place")` (on `bsonic.geo`
  fields) are declared the same way; `2d` and wildcard indexes are created with
  `Collection.create_indexes()`.
- GeoJSON values: `from bsonic import geo`, fields of `geo.Point`, `geo.Polygon`, `geo.Geometry`
  (any), ...; `geo.Point(longitude=10.75, latitude=59.91)` (keywords: a swapped pair still validates), `geo.Polygon(exterior, *holes)` with closed rings,
  checked when made (ranges, finite numbers, ring lengths), stored as GeoJSON objects; fields also
  take the GeoJSON mapping. Store several in one field as `geo.MultiPoint`/`geo.MultiPolygon`, not
  a list.
- `shard_key = bsonic.ShardKey("customer_id", "id")` makes its fields immutable and filters writes
  on them; calls by id take its values as keywords (`orders.get(order_id, customer_id=c)`).
  `client.shard_collection(Order)` shards on test clusters.

### Pydantic models

<!-- check-setup
ada = await Customer.create(client, email="ada@example.com", name="Ada")
-->
<!-- check: alone -->
```python
from typing import Annotated
from pydantic import BaseModel, Field


class Address(BaseModel):  # plain pydantic models nest as embedded documents
    city: str


class Customer(bsonic.PydanticModel, collection="customers"):  # uv add 'bsonic[pydantic]'
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    visits: int = Field(default=0, ge=0)
    address: Address | None = None
    version: Annotated[str | None, bsonic.Version()] = None


await ada.increment(bsonic.attr(Customer.visits))  # bsonic.attr() types a path for type checkers
```

Markers: `bsonic.Id()`, `Unique()`, `Indexed()`, `StoredName(...)`, `CreatedAt()`,
`UpdatedAt()`, `Version()`, `TTL()`, `UseCodec(...)`. Types bsonic does not store itself
(`HttpUrl`, IP addresses, dataclasses) are stored as pydantic dumps them to JSON, unless their
class has a codec of its type (`__bsonic_codec__`, `bsonic.register_codec()`). A class of your
own with a JSON form of its own (a timestamp class that dumps RFC 3339 text) and no codec is
stored as that text without an error: give it a codec of its type if other programs store it as
a number. A
`PydanticModel` has every repository operation of a `bsonic.Model`; bsonic imports pydantic only
when it is used. pydantic 2.11 or later.

To type checkers a pydantic class's attribute is the field's value (`Order.total` a `float`), so
every argument that takes a path takes `bsonic.attr(...)` of it, not only conditions and update
actions: `fetch(bsonic.attr(Order.customer), through=(bsonic.attr(Customer.region),))`, `join()`,
`lookup()`, `group()`, the accumulators (`bsonic.sum(bsonic.attr(Order.total))`), expressions,
`sort()` and `ids()`. Without it everything runs, and pyright says only `"Ref[Customer]" is not
assignable to "_RefPath"` or `No overloads for "sum"`. A path through a list of embedded models
goes on from the list's: `bsonic.attr(Order.lines).product` (a `Path[Any]`).

A model with validators validates each document it reads, before any reference is fetched, and
validates an instance again before each write: a validator that derives a value from referenced
documents (`self.customer.value`) computes it only when `not bsonic.is_stored_validation(info)`
(construction; `True` for bsonic's reads and revalidations) and `self.customer.fetched` (an
assignment to an instance read without its references runs the validators with the predicate
`False`), and only while the field is unset (assigning runs the validators again), else reads fail
with `DocumentDecodeError` and saves and assignments with `RefNotFetchedError`.

### Describing a model

`bsonic.schema_of(Model)` is the way to ask a class what it declares (never read `__bsonic_*`
attributes): a frozen `ModelSchema` with `collection`, `database`, `id`, `fields` (by Python name:
`stored_name`, `type.kind`, `type.name`, `required`, `default`, `min_length`..., `unique`,
`secret`, `reference`, `on_delete`, `store_none`), `properties` (stored properties), `indexes`, `shard_key`,
`entities` (polymorphic classes) and the class options. No I/O, the same for `PydanticModel`;
`print(bsonic.schema_of(Model))` shows the fields, indexes and entities as a table.

## 4. Queries and paths

`User.age` is a typed path. Comparisons and methods build conditions, sort keys and update
actions; values are checked by the field when they are built.

| Python | MongoDB |
| --- | --- |
| `User.age >= 18`, `==`, `!=`, `<`, `between(18, 65)` | `$gte`, `$eq` (always), `$ne`, `$lt`, `$gte`+`$lte` |
| `User.age == None` | null or missing |
| `User.age.is_in([...])`, `.not_in([...])`, `.exists()`, `.not_exists()` | `$in`, `$nin`, `$exists` |
| `User.address.city == "Oslo"` | `address.city` (nested paths are checked against the class) |
| `User.tags.contains("x")`, `.contains_all([...])`, `.contains_any([...])`, `.size() == 2` | array element, `$all`, `$in`, `$size` |
| `User.lines.elem_match(Line.sku == "x", Line.qty >= 2)` | `$elemMatch` |
| `User.email.starts_with(text)`, `.ends_with(text)`, `.contains_text(text)`; case-sensitive, each takes `ignore_case=True` | escaped `$regex`: safe for user input |
| `User.email.regex("^ada", ignore_case=True)` | `$regex` of a `LiteralString` pattern |
| `bsonic.text_search("flat white -decaf")`, `.sort(bsonic.text_score())` | `$text` (needs a text index; the search is a value, safe for user input); best first |
| `Cafe.location.near(point, max_distance=500)`, `.within(polygon)`, `.within_distance(point, 500)`, `.intersects(geometry)` | `$near` (nearest first, meters, 2dsphere index), `$geoWithin`, `$centerSphere`, `$geoIntersects` |
| `a & b`, `a \| b`, `~a`; `bsonic.and_()`, `or_()`, `not_()` | `$and`, `$or`, `$not`/`$nor` |
| `bsonic.F("legacy.code")` | an undeclared key (a `LiteralString`) |
| `bsonic.path(User, name, allow=(User.email, User.age))` | a path chosen by an API client, through an allowlist |
| `bsonic.raw_filter({...})` | MongoDB's own filter, sent as given |
| `User.age.desc()`, `User.age.asc()`, `User.age` | sort keys |

A condition is not a `bool`: `and`, `or`, `not` and `if condition` raise `TypeError`.
`condition.to_filter()` shows the filter (and passes it to a `Collection`).

Text search and places follow MongoDB's rules, checked when built: one `text_search()` per query,
never under `~` (use `-word` in the search), with `hint()` or beside `near()`, and under `|` never
beside a comparison of two fields or of a computed value, `!=` of an expression, an array's size, or
`~` of an `|` of several conditions or of such a comparison (an index must answer
each other condition of the `|`: `_id`, or a field with an index; MongoDB refuses the rest when sent);
`sort(bsonic.text_score())` needs one, and takes no pages; in an aggregation
`match(bsonic.text_search(...))` comes first, `sort(bsonic.text_score())` ranks the matches (an
aggregation leaves them unordered without it) and `project(Hit, score=bsonic.text_score())` reads the
score, which no stage after `group()` can (project it into a field before `group()`). One `near()` per query, never under `|`/`~`, in `count()`, `join()`, an aggregation or pages
without a `sort()`: on a field of points use `within_distance(center, meters)` there (the same
documents); on lines and polygons it finds only shapes entirely inside the circle, so use a
`$geoNear` stage (`aggregate().stage(bsonic.raw_pipeline([{"$geoNear": ...}]))`).

Update actions: `set(v)`, `remove()`, `increment(n)`, `decrement(n)`, `add(n)` (numbers),
`mul(n)`, `min(v)`, `max(v)`, `append([...])`, `prepend([...])`, `push(*v, slice=, sort=)`,
`pull(v or condition)`, `pop_first()`, `pop_last()`, `add({...})`/`discard({...})` (sets),
`set_on_insert(v)`, elements by index (`User.lines[0].qty.set(3)`), every element
(`User.lines.each().qty.increment()`) and matching ones
(`User.lines.where(Line.sku == "x").qty.set(0)`); `set()` of a typed expression that MongoDB
computes from the document (`Order.total.set(expr.sum_of(Order.lines, Line.qty * Line.price) +
Order.fee)`, `from bsonic import expr`: a sum over the elements of an array needs no raw stage);
`bsonic.raw_update({...})` and `bsonic.raw_pipeline([...])` for the rest. An action whose result depends on the stored value
carries a guard (`increment(10)` of a field with `le=150` needs `{"$lte": 140}`): when it fails,
nothing changes and `ValidationError` names the field. Actions that would change the id,
`updated_at` or `version`, overlap, or go through an array without naming elements are refused
when built.

## 5. Reading

What is on the class, what on the repository and what on an instance:

| On the class: `User.x(client, ...)` (the client optional) | On the repository: `client.model(User).x(...)` | On an instance a repository read or wrote |
| --- | --- | --- |
| `get(id)`, `get_or_raise(id)`, `find(*conditions)`, `find_one(*conditions)` (`find(...).first()`), `aggregate()`, `create(**values)` (field values) | the same, but `create(instance)` (an instance, never values); and every other operation: `exists`, `refresh`, `batch_get`, `estimated_count`, `put`, `save`, `update(instance or id, ...)`, `delete(instance or id)` (by id: no hooks), `get_or_create`, `find_one_and_update`, `find_one_and_delete`, `update_many`, `delete_many`, `batch_create`/`batch_put`/`batch_delete`, `without_hooks()`, `with_options()`, `watch()` | `save()`, `put()`, `update(*actions)`, `increment()`, `decrement()`, `add()`, `refresh()`, `delete()` (its hooks run), `create([client])` for a new one; `save`, `put`, `update`, `delete` and `refresh` take a client or a session first (`await user.save(session)`) |

A model's own `delete()` (a soft delete that sets `deleted_at` and saves) overrides the instance
method as any method: with its two overloads (`returning: Literal[True]` gives `Self | None`,
`Literal[False]` gives `bool`), or as below, taking the client first and the other keywords as
`**options`; a signature without the client first or without the keywords fails type checks. Pass
`returning=` to `super().delete()` explicitly, as below: with `returning` only inside `**options`,
pyright cannot pick an overload, and its strict mode refuses the unknown result
(`reportUnknownVariableType`).

<!-- check-setup
from datetime import UTC, datetime
from typing import Any, override

from bsonic import Attr, field
-->
<!-- check: alone, strict -->
```python
class Note(bsonic.Model, collection="notes"):
    text: Attr[str]
    deleted_at: Attr[datetime | None] = field(default=None)

    @override
    async def delete(
        self, client: bsonic.Client | bsonic.Session | None = None, /, *, soft: bool = False, **options: Any
    ) -> Any:
        if soft:
            self.deleted_at = datetime.now(UTC)
            await self.save(client)
            return self
        if options.pop("returning", True):
            return await super().delete(client, returning=True, **options)
        return await super().delete(client, returning=False, **options)


note = await Note.create(client, text="draft")
await note.delete(soft=True)  # kept, with deleted_at set
assert await note.delete(returning=False)  # deleted: True
```

<!-- check-setup
await User.create(client, email="vip@example.com", name="Vip", age=40, tags=["vip"])
-->
<!-- check -->
```python
users = client.model(User)  # the same repository on every call

user = await users.get(user_id)  # None when missing (User.get(client, user_id) is the same)
user = await users.get_or_raise(user_id)  # DocumentNotFoundError (.id); User.get_or_raise(client, user_id) too
await users.exists(user_id)
await users.refresh(user)  # read again, in place
many = await users.batch_get([id1, id2])  # in the order given; missing ones left out

query = users.find(User.age >= 18, User.tags.contains("vip")).sort(User.name).limit(50)
async for user in query:  # batch by batch, the next batch read ahead
    ...
first = await query.first()  # or None
only = await query.one()  # DocumentNotFoundError for none, ValueError for several
every = await query.all()
count = await query.count()  # exact (countDocuments)
any_ = await query.exists()
cities = await users.find(User.active == True).distinct(User.city)  # list[str]; a list field gives its elements
ids = await query.ids()  # the ids alone, in the query's order (list[Any]; ids(Model.<id field>) types them)
await query.limit(0).all()  # []: limit(0) is no documents, and sends nothing
cards = await query.only(User.name, User.email).all()  # partial instances (exclude() is the reverse)
summaries = await query.project(UserCard).all()  # list[UserCard]: a smaller Document or BaseModel
lean = await query.read_only().all()  # no copy of the bytes: save()/update() refuse them
async for document in query.raw():  # bsonic.RawDocument: a read-only mapping, decoded on access
    ...
await users.estimated_count()  # from the collection's metadata

async with users.find(User.age >= 18).cursor() as cursor:  # closes the server cursor at the end
    async for user in cursor:
        ...
```

Builders return new queries: `filter()`, `sort()`, `limit()`, `skip()`, `batch_size()`,
`prefetch(n)` (batches read ahead, default 1), `hint(User.by_email)`, `comment()`,
`timeout(seconds)`, `on_decode_error(policy)`, `page_size()`, `after(cursor)`, and, for what the
server does with the read, `collation({"locale": "en", "strength": 2})` (the mapping of
`bsonic.Index(..., collation=...)`: the query then uses a collation index), `allow_disk_use()`
(large sorts) and `read_preference("secondaryPreferred")`. `await query.explain()` returns the
server's plan (`plan["queryPlanner"]["winningPlan"]` shows `IXSCAN` or `COLLSCAN`;
`explain("executionStats")` runs the query and adds `executionStats`). The in-memory MongoDB refuses
a collation other than the simple one and `explain`, by name.

<!-- check -->
```python
recent = users.find(User.age >= 18).sort(User.created_at.desc()).page_size(50)
page = await recent.page()  # page.items, page.cursor (None on the last page)
next_page = await recent.after(page.cursor).page()  # keyset: nothing skipped or repeated
```

`distinct()` is MongoDB's (values in its order of comparison, a 16 MiB reply) and refuses
`skip()`/`limit()`; its values are decoded with the field's type.

Partial instances (`only()`, `exclude()`: top-level fields; pydantic models refuse both) always
read the id, the version, the shard key and the type attribute. A field not read raises
`FieldNotLoadedError` (an `AttributeError`); `save()` writes only the changes to fields read, and
`put()`, `create()` and `copy()` refuse them (`refresh()` makes them whole). `project(Class)` reads
the fields of a smaller class by their stored names (`field(stored_name="_id")` for the id) and
returns unbound instances; it and `raw()` return a `ProjectedQuery` that only reads, so call
them last. Use `read_only()`, `project()` or `raw()` for bulk reads that never save.

Cursors are opaque text that cannot change the filter, but are not signed: never use them for
authorization. `after()` raises `bsonic.InvalidCursorError` (also a `ValueError`) for a cursor that is
not a page's or is of another order, and the read for one too deep for the query's filter: a cursor that came in a
request is input, so catch it around both. `page()` refuses `skip()`/`limit()` (`pages()` only `skip()`), sorts on secret
fields (or documents that hold one) and on fields whose values MongoDB sorts across types
(`str | int`, `Any`, arrays).

### A default client

The client (or session) of `User.get`, `User.find`, `User.aggregate`, `User.create` and
`user.create()` is optional. A call without one uses the innermost `bsonic.use(client)` block of
the current context, else the process-wide `bsonic.set_default_client(client)`; with neither, it
raises `TypeError` before any I/O. A client passed explicitly always wins.

<!-- check-setup
order = Order(customer=bsonic.Ref(ada))
-->
<!-- check -->
```python
with bsonic.use(client):  # this block and the tasks created in it; blocks nest
    user = await User.get(user_id)  # User | None, as User.get(client, user_id)
    adults = await User.find(User.age >= 18).sort(User.name).all()
    await User.create(email="bo@example.com", name="Bo")
    await User(email="cy@example.com", name="Cy").save()  # unbound: through the current client
    async with bsonic.current_client().transaction() as tx:  # for what is not a model call
        tx.create(order)

bsonic.set_default_client(client)  # process-wide: any task, thread or event loop
bsonic.set_default_client(None)  # clears it
```

- A first positional argument is the client only when it is a `bsonic.Client` or a
  `bsonic.Session`: `User.get(user_id)` reads the id. `None` is never "no client":
  `User.find(None)` raises `TypeError`, and `bsonic.use()` refuses `None` and sessions.
- Instances read or written without a client stay bound to the client that did it, also after
  the block. Methods of instances nothing read or wrote use the current client, as
  `client.model(User).save(user)` would.
- Concurrent tasks do not see each other's blocks; a thread sees one only through a copied
  context (`asyncio.to_thread` copies it, and `threading.Thread` does on free-threaded 3.14+).
- Web applications: a `use()` block in the lifespan does not reach request handlers (another
  task); call `set_default_client(client)` there and `set_default_client(None)` before the
  client closes, or wrap requests in `use()` with a middleware.
- In `run_transaction`'s function, pass the session: a call without a client is not in the
  transaction.
- Tests: wrap each test in `with bsonic.use(memory_client):` (section 17).
- Repository subclasses (`UserRepository(client)`), transactions, batch writers and collections
  keep taking the client explicitly.

## 6. Writing

| Call | MongoDB | Refused with |
| --- | --- | --- |
| `users.create(user)`, `User.create(client, **values)`, `user.create(client)` (the client optional) | `insertOne` | `DocumentAlreadyExistsError`, `UniqueConstraintError` |
| `users.put(user)` / `user.put()` | `replaceOne` with upsert, by id | `UniqueConstraintError` |
| `users.save(user)` / `user.save()` | new: `create()`; loaded: `updateOne` of what changed, filtered on id and version read | `DocumentNotFoundError`, `VersionConflictError` |
| `users.update(user or id, *actions)` / `user.update(...)` | `findOneAndUpdate`, returns the stored result | `DocumentNotFoundError`, `VersionConflictError` (a stale instance), `ConditionalCheckFailedError` (a `condition=` that does not hold, a version you compare included), `ValidationError` (a guard) |
| `users.delete(user or id)` / `user.delete()` | `findOneAndDelete`, returns what it deleted or `None` (`returning=False`: `deleteOne`, returns whether it deleted) | `VersionConflictError` |

- `save()`, `update()` and `delete()` take `condition=` (`ConditionalCheckFailedError`, with the
  stored document in `.document`). Every write of a model raises `UniqueConstraintError` when a
  unique index refuses it.
- `update(..., returning=False)` sends `updateOne` and returns `None` (refresh before saving
  again). `update(..., upsert=True)` creates a complete document (defaults through
  `$setOnInsert`). `update()` of an instance with unsaved assignments raises `ValueError`.
- `delete(..., returning=False)` sends `deleteOne` and returns `True`, or `False` when the document
  was gone; the version check, `condition=`, hooks and delete rules are as without it. Use it when
  the deleted document is not needed.
- Instance shortcuts: `user.increment(User.visits)`, `user.decrement(...)`,
  `user.add(User.roles, "admin")`, `user.update(*actions)`, `user.refresh()`, `user.delete()`,
  `user.is_loaded`. Unbound instances (new, `copy()`, `from_document()`, unpickled) go through
  the current client (`bsonic.use()`, `set_default_client()`) as `client.model(User)` would, and
  raise `RuntimeError` without one.
- Writes by filter: `find_one_and_update(condition, *actions, sort=...)`,
  `find_one_and_delete(condition, sort=...)`, `update_many(condition, *actions)`,
  `delete_many(condition)` (`bsonic.raw_filter({})` for every document), `update_many(..., upsert=True)`
  (inserts one document with the `set_on_insert()` defaults of `update(id, upsert=True)`; an action
  whose guard joins the filter, such as `increment()` of a field with `le=`, needs equalities on a
  unique index's fields, or the upsert would insert beside a document the guard skips), and the
  query's `Model.find(client, cond).update(*actions)` / `.delete()` (refused with a `sort()`, `skip()`,
  `limit()`, a projection or no condition). They run no hooks; `tx.update_many(cond, *actions)` and
  `tx.delete_many(cond)` register them in a transaction (`model=` when the filter has no path).
- Rules across fields (`@bsonic.validator`, `@model_validator`) run before `create()`, `save()`,
  `put()`, and an `update()` of an instance whose actions all `set()`/`remove()` fields (on the
  instance with those values applied, and with an upsert's `set_on_insert()` values as an insert
  would store them; a refusal raises `ValidationError`, nothing sent). They
  cannot run for other updates (increments, appends, pipelines, a mix with them) or writes by id or
  filter (`update(id, ...)`, `update_many()`, `find_one_and_update()`): put a rule those must keep
  in `condition=`, or read, change and `save()`. Such an update that breaks one is applied; on a
  pydantic model its result then fails to read, with a `DocumentDecodeError` that says the update
  was applied (do not retry it).
- Hooks run around writes of instances (`before_save` on create/put/save, `before_update` on
  update and the increment family, `before_delete`), the client's (`client.hook()`) after the
  model's; writes by id or filter (`users.delete(user_id)`, `delete_many()`), and the documents a
  delete rule deletes or changes, run none.

## 7. Unique values and versions

<!-- check-setup
members = client.model(Member)
await client.ensure_indexes(Member)
email = "m@example.com"
org = bsonic.ObjectId()
-->
<!-- check -->
```python
try:
    await members.create(Member(email=email, org_id=org, number=7))
except bsonic.UniqueConstraintError as error:
    error.field, error.fields, error.index, error.value  # "email", ("email",), "email_1", the value

member, created = await members.get_or_create(Member.email == email, org_id=org, number=7)
```

`get_or_create()` needs equality on the fields of a unique index (or the id), so that racing
callers create one document. With `bsonic.version()`, `save()`, `update()` and `delete()` of a
stale instance raise `VersionConflictError`: `refresh()`, apply the change again, write.

A write that raised `WriteOutcomeUnknownError` (or was cancelled after it may have been sent) is
remembered by its instance: the instance's next write reads the document first and does not send
again a write that was applied. A write that must apply exactly once needs a version.

## 8. Batches

<!-- check-setup
order = Order(customer=bsonic.Ref(ada))
new_users = [User(email="n1@example.com", name="N1")]
users_to_write = [User(email="w1@example.com", name="W1")]
other_id = bsonic.ObjectId()
account = await Account.create(client, balance=100)
amount = 10
cart = await Cart.create(client)
old_cart = await Cart.create(client)
-->
<!-- check -->
```python
result = await users.batch_create(new_users)  # result.created: how many (an int)
await users.batch_put(users_to_write)  # .created, .replaced (counts)
await users.batch_delete([user, other_id])  # .deleted (a count)

async with client.batch_writer() as batch:  # any models, sent when the block ends (or flush())
    batch.create(order)
    batch.update(account, Account.balance.decrement(amount))
    batch.save(cart)
    batch.delete(old_cart)
```

One call: a `bulkWrite` command on MongoDB 8.0 and later; before 8.0, an `insert_many` per
collection and a request per other write. Each write behaves as the repository's method of the
same name, but for one difference: `batch.update()` leaves the instance as it was (a `bulkWrite`
returns no documents, as with `update(returning=False)`), where `update()` and `tx.update()`
refresh it, so `refresh()` it before writing it again (or its next `save()` raises
`VersionConflictError`). Unordered by default (`ordered=True` stops at the first failure). **Not atomic**:
`BatchWriteError` has `.failed` (each with its own error), `.unsent` and `.result`. A write of a
batch whose outcome is unknown fails with `WriteOutcomeUnknownError` in `.failed` and is not sent
again. A batch cancelled while it is sent finishes the requests it sent (an `operation.cancelled`
event counts what its writes did), never sends the others, and its instances remember the writes
that may have been sent, as after a cancelled write of one document. A batch settles an
instance's earlier unknown write before it sends a new one (a read of each such instance, made
together): a write found applied is not sent again (`BatchWriteResult.found_applied` counts it),
and one a read cannot tell (an `update()` of a model without a version) is not sent and fails with
`WriteOutcomeUnknownError` (`.document` is the document as stored). Use versioned models or
transactions for writes that must apply once.

## 9. Transactions and sessions

<!-- check-setup
source = await Account.create(client, balance=100)
target = await Account.create(client, balance=0)
fees = await Account.create(client)
-->
<!-- check -->
```python
async with client.transaction() as tx:  # sent when the block ends; a block that raises sends nothing
    tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
    tx.update(target, Account.balance.increment(amount))
    tx.check(fees, Account.status == "active")  # the transaction commits only if this still holds
    tx.create(Transfer(source=source.id, target=target.id, amount=amount))
```

- A failed write raises `TransactionCanceledError` (`.errors`, `.cancellation_reasons`); nothing
  is applied. That includes a stale instance (`tx.update(task, ...)` of one that was written since
  it was read: `refresh()` it, or answer 409), where a lone `save()` raises `VersionConflictError`. On
  commit the instance of `tx.update()` is refreshed in place (no `refresh()` needed). Conflicts are retried by sending the same writes again, up to `timeout=` (120 s),
  then `TransactionConflictError`. `tx.check()` needs a versioned model.
- `await client.run_transaction(fn, timeout=30)` runs `async def fn(session)` in a transaction and
  runs it again after `TransientTransactionError`; it never runs it again after a commit whose
  outcome was unknown. Keep side effects outside it. In it, pass the session where a client goes:
  `Account.get(session, id)`, `session.model(Account)`, `collection.find_one(..., session=session)`,
  and first to the writes of an instance read outside it (`await account.save(session)`, `put`,
  `update(session, ...)`, `delete`, `refresh`), which otherwise run outside the transaction. A
  model's own `delete()`, `save()` or `refresh()` keeps that client first and passes it on:
  `async def delete(self, client=None, /, *, soft=False, **options)`.
- `client.start_session()` gives causally consistent sessions; `start_session(snapshot=True)` reads
  one point in time. A session runs one operation at a time: give each concurrent task its own.
- Transactions, snapshot reads and change streams raise `UnsupportedTopologyError` on a standalone
  server. A single-node replica set will do for development.

## 10. Aggregations

<!-- check -->
```python
class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")  # None: the users without an address
    users: Attr[int]
    average_age: Attr[float | None]


top = await (
    User.aggregate(client)  # or client.model(User).aggregate()
    .match(User.active == True)
    .group(User.address.city, users=bsonic.count(), average_age=bsonic.avg(User.age))
    .into(CityStats)
    .sort(CityStats.users.desc())
    .limit(10)
    .all()
)
```

Stages: `match()`, `sort()`, `skip()`, `limit()`, `group(by, **accumulators)`,
`project(Model, **fields)`, `unwind(path)`, `lookup(Other, local=..., foreign=..., into=...)`,
`lookup(Order.customer, into=...)` (a path of references: joins their target by id),
`stage(bsonic.raw_pipeline([...]))`, `into(Model)`. Accumulators: `bsonic.count()`, `sum()`,
`avg()`, `min()`, `max()`, `first()`, `last()`, `push()`, `add_to_set()` (`bsonic.sum`, `min`
and `max` are not in `from bsonic import *`). Paths are checked at each stage, and `into()` checks
before sending that the groups fill the result model. Values from user input in raw stages go
through `let(name=value)` and `$$name`. Options: `allow_disk_use()`, `batch_size()`,
`prefetch()`, `hint()`, `collation()`, `timeout()`, `comment()`, `read_preference()`,
`read_concern()`, `on_decode_error()`. Reads: `async for`, `first()`, `one()`, `all()`,
`cursor()`.

## 11. Change streams

<!-- check-setup
from bsonic import Attr


async def notify(order: object) -> None: ...


class Checkpoints:
    async def store(self, token: object) -> None: ...


checkpoints = Checkpoints()
saved = "..."
-->
<!-- check: alone, types -->
```python
class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str]


async with client.model(Order).watch(full_document="when_available") as stream:
    async for change in stream:  # bsonic.Change[Order]
        if change.operation_type == "update" and change.update and change.update.touches(Order.status):
            await notify(change.new)
        await checkpoints.store(change.resume_token.to_text())  # after the effect: at least once

stream = client.model(Order).watch(resume_after=bsonic.ResumeToken.from_text(saved))
```

`change.new`/`change.old` (post- and pre-images need `change_stream_images=True` and
`client.ensure_indexes(Order)`), `change.id`, `change.update.get(path)`. Streams resume by themselves after
failovers (`change_stream.resumed`); a dropped collection raises `ChangeStreamInvalidatedError`
(`.resume_token`), a change that does not decode `ChangeDecodeError` and the stream goes on.
`client.watch(Order, Payment)` watches several models; `collection.watch()`, `database.watch()`
and `client.watch()` give dict events.

## 12. Collections of dicts

<!-- check-setup
email = "ada@example.com"
user_id = bsonic.ObjectId()
-->
<!-- check: alone -->
```python
users = client["app"]["users"]  # or client.database("app").collection("users")
await users.insert_one({"email": "ada@example.com"})  # .inserted_id; the dict is not changed
await users.find_one({"email": {"$eq": email}})  # $eq for user input
docs = await users.find({"age": {"$gte": 18}}, sort={"age": -1}, limit=100, projection=["name"]).to_list()
await users.update_one({"_id": {"$eq": user_id}}, {"$set": {"name": "Ada"}})  # must use operators
await users.replace_one({"_id": {"$eq": user_id}}, {"name": "Ada"})  # must not
await users.find_one_and_update({"state": {"$eq": "queued"}}, {"$set": {"state": "running"}}, return_document="after")
await users.aggregate([{"$match": {"active": True}}]).to_list()
await users.create_index("email", unique=True)
await client["app"].command({"dbStats": 1})
```

Also `insert_many`, `update_many`, `delete_one`, `delete_many`, `count_documents`, `distinct`,
`find_raw_batches()` and `aggregate_raw_batches()` (BSON batches, not decoded), `list_indexes`,
`drop_index`, `drop`. Every BSON type has a Python type: `bsonic.ObjectId`, `Int64`, `Binary`,
`Timestamp`, `Regex`, `Code`, `MinKey`, `MaxKey`; datetimes are aware UTC. A value of a class
with a codec of its type (`__bsonic_codec__`, `bsonic.register_codec()`) is stored as its codec
encodes it (`{"at": {"$gte": Millis(5)}}`), and read back as stored; any other class is refused
(`InvalidDocumentError`), never stringified.

### Files (GridFS)

<!-- check-setup
data = b"\x89PNG..."
user_id = bsonic.ObjectId()
-->
<!-- check: alone -->
```python
avatars = client.gridfs("avatars")  # default database; client.database("media").gridfs() is "fs"
file_id = await avatars.upload("ada.png", data, metadata={"user": user_id})  # bytes, a file, (async) iterable
async for chunk in avatars.download(file_id):  # streamed, about 8 MiB per batch
    ...
image = await avatars.read(file_id, start=0, end=1024)  # or the whole file
async with avatars.download(file_id) as download:  # opens it, closes it at the end of the block
    download.file.length  # a GridFSFile[ObjectId]: id, filename, length, chunk_size, upload_date, metadata
    # or: file = await download.open(), then iterate, close() in a finally (a streamed response)
latest = await avatars.read_by_name("ada.png", revision=-1)
files = await avatars.find({"metadata.user": {"$eq": user_id}}, sort={"uploadDate": -1}).to_list()
record: bsonic.GridFSFile[bsonic.ObjectId] = await avatars.get(file_id)  # GridFSFileNotFoundError when missing
await avatars.rename(file_id, "ada-2.png")
await avatars.delete(file_id)
reports = client.gridfs("reports", id_type=str)  # ids of another type: given to upload(id=...)
```

Files are stored as every driver's GridFS stores them (PyMongo reads them, and the other way
round). Memory stays flat whatever the file's size (an upload adds about 30 MiB at its peak, a
download about 14 MiB); an upload writes its files document last (a partial file is never
visible), and deletes its chunks when it is cancelled or its source raises. `GridFSFile` is
generic in the bucket's id type: annotate `bsonic.GridFSFile[bsonic.ObjectId]` (`[str]` for
`id_type=str`), as strict type checkers refuse the bare name. The first write of an empty bucket
creates its indexes; `await bucket.ensure_indexes()` as a deployment step.

A model refers to a file with an `ObjectId` field; deleting the document does not delete the file
unless the field says the document owns it, `field(owns_files="bucket")`
(`Annotated[..., bsonic.OwnsFiles("bucket")]` in a pydantic model). Then every delete of the
model layer, and the cascade of a delete rule that reaches the documents, deletes their files once
it is applied (after its transaction commits); `rules=False` and changes of the field leave them.
A file it fails to delete is left behind (garbage a cleanup can find) with a `gridfs.files_left`
event, and the delete still returns. Don't delete files in an `after_delete` hook: a cascade runs
no hooks unless its rule says `hooks=True`, and `owns_files=` reads the file ids alone.

<!-- check-setup
from bsonic import Attr, field
-->
<!-- check: alone -->
```python
class Folder(bsonic.Model, collection="folders"):
    name: Attr[str]


class Attachment(bsonic.Model, collection="attachments"):
    folder: Attr[bsonic.Ref[Folder]] = field(on_delete="cascade", index=True)
    file_id: Attr[bsonic.ObjectId] = field(owns_files="attachments")


folder = await Folder.create(client, name="Q4")
file_id = await client.gridfs("attachments").upload("report.pdf", b"%PDF...")
await Attachment.create(client, folder=bsonic.Ref(folder), file_id=file_id)
await folder.delete()  # the folder, its attachments (a cascade), then their files
```

## 13. Read preference and concerns

<!-- check-setup
from bsonic import Attr

uri = "mongodb://localhost:27017"


class User(bsonic.Model, collection="users"):
    email: Attr[str]
-->
<!-- check: alone -->
```python
client = bsonic.Client(uri, write_concern=bsonic.WriteConcern.majority(timeout=5))
reports = client["app"]["orders"].with_options(read_preference=bsonic.ReadPreference.secondary_preferred())
await reports.find({}, read_concern="majority").to_list()
User.find(client, User.email.exists())  # repositories: client.model(User).with_options(read_preference="nearest")
```

Client, database, collection and call: the narrowest one applies. `w=0` is refused (every write's
outcome is known). Operations in a transaction take the transaction's settings.

## 14. Configuration

`bsonic.Client(uri="mongodb://localhost:27017", *, ...)`: the connection string says what MongoDB's
format defines (hosts, `replicaSet`, TLS, credentials, `mongodb+srv://`); keywords override it.

| Option | Default | Meaning |
| --- | --- | --- |
| `app_name` | none | Shown in server logs; fail points match it |
| `username`, `password`, `auth_source` | from the URI | Credentials |
| `timeout` | none | Limit of each operation, waits included |
| `server_selection_timeout`, `connect_timeout` | 30 s, 10 s | Waiting for a server, a connection |
| `max_pool_size`, `min_pool_size`, `max_idle_time` | 100, 0, none | Connection pool per server |
| `retry_reads`, `retry_writes` | `True` | The driver's one retry |
| `read_preference`, `read_concern`, `write_concern` | MongoDB's | See section 13 |
| `compressors` | none | `"snappy"`, `"zlib"` |
| `slow_operation_threshold` | none | Emit `operation.slow` above it |
| `logging` | default levels | `bsonic.LoggingConfig(levels=..., disabled=..., include_fields=...)` |
| `telemetry` | `bsonic.Telemetry()` | OpenTelemetry (recorded once an SDK is configured); `None` turns it off |
| `default_database` | the URI's | Database of models whose class names none |
| `collection_prefix`, `collection_names` | none | Environments sharing a deployment: `"dev_"` + `users` |

## 15. Errors

Every error derives from `bsonic.BsonicError` and has `.retryable`, `.message`, `.operation`;
server errors add `.code`, `.code_name`, `.labels`, `.details`. Messages never quote values.

| Error | Raised when | What to do |
| --- | --- | --- |
| `ValidationError` | A value or request is invalid, before it is sent (`.errors`); a `PydanticModel`'s constructor (also through `create(**values)`), `model_validate()` and assignments raise pydantic's own `pydantic.ValidationError` instead, a class of its own | Fix the input |
| `InvalidDocumentError` | A `ValidationError`: a value BSON cannot store or MongoDB would misread, such as a `dict` key that starts with `$` or holds `.`, documents nested over 100 levels, an integer over 64 bits; met by every write of user input into a `dict`, `JsonValue` or `Any` field (`.errors` names the path) | 422; fix or refuse the input |
| `DocumentTooLargeError` | A `ValidationError`: a document or update over MongoDB's 16 MiB limit (before it is sent, or the server's `BSONObjectTooLarge`) | 413, or store the large value elsewhere and keep a reference |
| `DocumentNotFoundError` | `get_or_raise()`, `one()`, `refresh()`, a write of a missing document (`.id`); `GridFSFileNotFoundError`, a GridFS file by id or name | 404, or create it |
| `GridFSCorruptFileError` | A GridFS file's chunk is missing or of the wrong size (`.id`, `.n`) | Upload it again, or read from the primary |
| `InvalidCursorError` | `after()` of something that is not the cursor of a page of the query's order (also a `ValueError`) | Answer 400; pass `page.cursor` back as returned |
| `DocumentAlreadyExistsError` | `create()`, or a GridFS upload, of a taken id | Another id, or `put()` |
| `UniqueConstraintError` | A unique index refused a value (`.field`, `.fields`, `.index`, `.value`) | Ask for another value. A test that expects it and gets `DID NOT RAISE` has no index: `bsonic_index_modules` does not name the model's module (the plugin's hint says what it ensured) |
| `VersionConflictError` | Another writer changed the document since it was read | `refresh()`, re-apply, retry |
| `ConditionalCheckFailedError` | `condition=` did not hold (`.document`) | Decide again from the stored document |
| `TransactionCanceledError` | A write of `client.transaction()` failed (`.errors`, `.cancellation_reasons`) | Inspect, decide again |
| `TransactionConflictError` | A transaction kept conflicting until its timeout; nothing applied | Retry later |
| `BatchWriteError` | Writes of a batch failed (`.failed`, `.unsent`, `.result`) | Handle each failure |
| `WriteOutcomeUnknownError` | A write (or commit) was sent and got no answer: it may have been applied | Read back before writing again |
| `DuplicateKeyError`, `WriteError`, `BulkWriteError`, `WriteConcernError`, `CommandError` | The server refused a write or command (collections of dicts); `WriteConcernError`: applied, not acknowledged | Check `.code` |
| `DocumentDecodeError`, `ChangeDecodeError` | A stored document or change does not fit its model | Fix the data, an `@bsonic.upgrade`, or `on_decode_error` |
| `NetworkError`, `ServerSelectionError`, `OperationTimeoutError` | Connection, server selection or time limit (retryable; a write that was not sent) | Retry later |
| `UnsupportedTopologyError` | Transactions, snapshot reads or change streams on a standalone server | Run a replica set |
| `ConfigurationError`, `AuthenticationError`, `ShutdownError` | Settings, credentials, a closed client | Fix and create a client |
| `UnsupportedFeatureError` | The in-memory MongoDB does not implement it (also `NotImplementedError`) | Test against a server |

## 16. Observability

<!-- check-setup
import logging

logger = logging.getLogger(__name__)


async def handle_request() -> None: ...
-->
<!-- check: alone -->
```python
import logging

logging.getLogger("bsonic").setLevel(logging.INFO)  # events go to bsonic.<category> loggers


@client.on("operation.slow")  # a kind or a glob; sync or async; hooks never break operations
def slow(event: bsonic.Event) -> None:
    print(event.message, event.fields)


with bsonic.collect() as usage:  # every operation in the block and the tasks it starts
    await handle_request()
logger.info("mongodb usage", extra=usage.summary())
# usage.records: one OperationRecord each (.operation, .command, .collection, .model, .documents_read,
# .duration): a test asserts the reads of a request, so that an N+1 cannot come back (section 18).


async def guard(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
    return await call_next(request)  # refuse, time, audit; never sees documents


client.use(guard)  # returns a function that removes it
client.metrics()  # counters per operation, and each server's pool
```

OpenTelemetry (`pip install 'bsonic[otel]'` and an SDK): a `CLIENT` span per command (`find
users`), model operations as `INTERNAL` spans (`User.save`), and `db.client.operation.duration`,
returned rows, documents written, bytes, retries and connection pool metrics. `bsonic events`
lists every event kind with its default level.

## 17. Testing

Use the plugin: it is opt-in (no entry point), works with pytest-asyncio (auto and strict mode),
anyio and pytest-xdist, and replaces the fixtures every application writes.

```toml
# pyproject.toml
[tool.pytest.ini_options]
asyncio_mode = "auto"                    # pytest-asyncio
asyncio_default_fixture_loop_scope = "function"  # without it pytest-asyncio warns on every run
bsonic_use = true                        # every test runs inside bsonic.use(its client)
bsonic_index_modules = ["myapp.models"]  # ensure these models' indexes for each test ("*": all)
# bsonic_server_version = "7.0" / bsonic_topology = "standalone" choose what memory answers as
```

<!-- check: script -->
```python
# conftest.py (the root of the tests)
pytest_plugins = ["bsonic.testing.pytest"]
```

<!-- check-setup
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]
-->
<!-- check: alone -->
```python
# test_signup.py
import pytest

import bsonic


async def test_signup_refuses_a_taken_email() -> None:
    await User.create(email="ada@example.com", name="Ada")  # no client: bsonic.use() is active
    with pytest.raises(bsonic.UniqueConstraintError):
        await User.create(email="ada@example.com", name="Bob")
    assert await User.find().count() == 1  # each test has a fresh in-memory MongoDB


async def test_signup_stores_the_name(bsonic_client: bsonic.Client) -> None:  # annotated for strict checkers
    await User.create(bsonic_client, email="grace@example.com", name="Grace")
    stored = await bsonic_client.collection("users").find_one({"email": "grace@example.com"})
    assert stored is not None and stored["name"] == "Grace"  # the document as stored, in the test's database
```

- Fixtures: `bsonic_client` (a client of its own for each test, closed after it), `bsonic_use`
  (that client inside `bsonic.use()`; every test when `bsonic_use = true`), `bsonic_store` (the
  test's `testing.MemoryStore`, to share between clients) and `bsonic_client_options` (override it
  to return `Client` keyword arguments). A test that needs the client takes `bsonic_client:
  bsonic.Client` (annotated: pyright's strict mode refuses an unknown parameter), and reads what it
  wrote through `bsonic_client.collection("users")`, which is in the test's own database (a server
  run names it `bsonic_test_...`: never `client["test"]`).
- Against a server: `--bsonic-uri mongodb://...` or `BSONIC_TEST_URI`; the same tests, each in a
  database it finds as new (with `bsonic_index_modules`, the worker's own, emptied after each test;
  without, one of its own, dropped after it). `@pytest.mark.bsonic_server("reason")` skips a test
  unless one is given (for what the in-memory MongoDB refuses).
- `client.ensure_indexes()` with no models takes every model defined so far
  (`bsonic.declared_models()`; `module="myapp"` limits it; models defined inside functions are
  left out, so a test's own model is named: `ensure_indexes(Local)`).
- Without the plugin, a fixture does the same by hand:

<!-- check-setup
import bsonic
from bsonic import Attr


class User(bsonic.Model, collection="users"):
    name: Attr[str]
-->
<!-- check: script -->
```python
import pytest

import bsonic
from bsonic import testing


@pytest.fixture
async def client():
    # MongoDB 8.0, a replica set of one member; memory_client(server_version="7.0") or
    # memory_client(topology="standalone") to test those.
    async with testing.memory_client() as client:
        await client.ensure_indexes(User)
        with bsonic.use(client):  # pytest-asyncio runs the test in the fixture's context
            yield client
```

- Avoid `set_default_client()` in tests: it is shared by the whole process.
- `testing.inject_fault(client, commands="insert", error="not_primary", times=2)`; also
  `close_connection=True`, `lose_response=True` (applied, answer lost), `write_concern_error=64`,
  `latency=0.5`; `testing.clear_faults(client)`. Commands are MongoDB's: model updates and
  increments that return the document send `findAndModify`, `count_documents()` an `aggregate`,
  batches on 8.0 `bulkWrite`.
- `testing.MemoryStore` shared between clients (`memory_client(store=store)`), `store.reset()`;
  `testing.purge_expired(client)` for TTL indexes; `testing.capture_events(client, "operation.*")`.
- It answers change streams as a replica set does, with resume tokens of its own.
- It refuses, with `UnsupportedFeatureError`: collations other than the simple
  one, `$lookup` with a pipeline, `$where`, `$text` (`text_search()`),
  `$near` (`near()`), geospatial operators on stored lines and polygons, bitwise operators, `2d`
  and wildcard indexes, positional (`$`)
  updates and projections, and stages, accumulators and expression operators it does not
  implement yet. Its clock is the real one (`created_at` and `updated_at` are real timestamps, so two
  writes in one millisecond can share one: a test that needs `updated_at` to move waits a few
  milliseconds); what does not happen by itself is a TTL delete, which waits for `purge_expired()`.

## 18. Recipes: a web application

The parts a service built on FastAPI (or another ASGI framework) needs, in the order an
application meets them. The bsonic code of the blocks is run by CI on the in-memory MongoDB; the
FastAPI and Strawberry glue around it is shown as the shape to follow.

### Native model or `PydanticModel`

| | `bsonic.Model` | `bsonic.PydanticModel` |
| --- | --- | --- |
| Fields | `name: Attr[str] = field(min_length=1)` | `name: str = Field(min_length=1)`; bsonic's options are markers in `Annotated[...]`: `bsonic.Unique()`, `Indexed()`, `CreatedAt()`, `UpdatedAt()`, `Version()`, `OnDelete("cascade")` |
| Paths in queries, updates, `fetch()`, aggregations | `User.age > 18`, `User.visits.increment()`, `fetch(Task.project)` | `bsonic.attr(User.age) > 18`, `fetch(bsonic.attr(Task.project))`, `bsonic.sum(bsonic.attr(Order.total))`: a class attribute is a plain `int` to type checkers (pyright refuses it where a path goes), and `User.deleted_at == None` is a `bool` |
| References | `Attr[bsonic.Ref[Org]]` with `field(on_delete="cascade")` | `bsonic.Ref[Org]` with `OnDelete("cascade")` |
| Embedded documents | `class Line(bsonic.Document)` with `Attr[...]` fields | `class Line(pydantic.BaseModel)` with plain fields (`qty: int`); a `bsonic.Document` or `Attr[...]` in a pydantic model is refused |
| Server-set fields | `Attr[datetime] = bsonic.created_at()` | `Annotated[datetime \| None, bsonic.CreatedAt()] = None` (`None` until the first write) |
| In an API | convert by hand (`{"id": str(user.id), ...}`) | a response model and request body as it is; `model_dump_json()` writes a `Ref` as its id |

Both kinds take the same repository calls, queries, transactions and delete rules, and can refer
to each other. Choose pydantic where the model crosses the API and needs validation of input;
native models where the fastest reads and the typed paths matter more.

For type checkers: write `bsonic.Ref(Project, project_id)` or `bsonic.Ref(project)` where a field
holds a reference (a bare id runs, and pyright refuses it); `client.model(Task)` is typed
`Repository[Task]` even when `repository=` names a subclass, so a helper does the `cast` once;
`pyright` needs `[tool.pyright] venvPath = "."`, `venv = ".venv"` in `pyproject.toml` when it does not
find the project's environment (without it every bsonic type is unknown).

### Soft delete, versions from the client, a move, and a delete rule

A `repository=` class is where "tasks that are not deleted" lives, so that `Task.find()`,
`Task.get()` and `client.model(Task)` all leave deleted ones out. Override `find()` and `get()`
with the base class's signatures (`get` takes `**shard_key`, or pyright refuses the override;
`get_or_raise()`, `batch_get()` and `Query` reads go through them, `exists()` and `refresh()` do
not). Delete rules and bsonic's own bookkeeping read through the base class, so a cascade deletes
soft-deleted documents too; `Repository[Task].find(repo, ...)` is how your own code does that.
Writes by id (`update(task_id, ...)`, `delete(task_id)`), `update_many()`, `delete_many()` and
aggregations do **not** have the filter: an edit of a deleted task by id succeeds. Read it first
with `get()`, which answers `None` for a deleted one (404), as `rename()` below does.

A client that edits a document sends the `version` it read. `update()` with a `condition` applies
the change only if that version is still the stored one, in one write: no read-modify-write, no
race. The condition failing raises `ConditionalCheckFailedError` (a stale version, answer 409), a
missing document `DocumentNotFoundError` (404). A soft delete changes the version too, so an edit
that raced with it is a 409. When the condition also names the soft-delete marker (edit only a
live task, restore only a deleted one), `ConditionalCheckFailedError` does not say which part
failed: its `.document` is the stored task, so the handler reads `deleted_at` from it and answers
404, 409 or "not deleted" as it should. (`task.save()` does the same check for an instance
you read yourself; both change `version`.) A change of several documents is a transaction: `tx`
writes are sent at the end, and the instances are refreshed when it commits; one that was written
by someone else since you read it makes the transaction raise `TransactionCanceledError`.

<!-- check: alone -->
```python
from datetime import UTC, datetime
from typing import Annotated, Any, cast, override

import bsonic
from pydantic import Field


class Project(bsonic.PydanticModel, collection="projects"):
    name: str = Field(min_length=1)


class TaskRepository(bsonic.Repository["Task"]):
    """Soft delete: reads leave out the tasks that have a deleted_at."""

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> "bsonic.Query[Task]":
        return super().find(bsonic.attr(Task.deleted_at) == None, *conditions)  # noqa: E711

    @override
    async def get(self, id: Any, /, **shard_key: Any) -> "Task | None":
        task = await super().get(id, **shard_key)
        return None if task is not None and task.deleted_at is not None else task

    def with_deleted(self, *conditions: bsonic.Condition | bool) -> "bsonic.Query[Task]":
        return bsonic.Repository[Task].find(self, *conditions)  # the base class's find: every stored task


class Task(bsonic.PydanticModel, collection="tasks", repository=TaskRepository):
    title: str = Field(min_length=1)
    project: Annotated[bsonic.Ref[Project], bsonic.OnDelete("cascade"), bsonic.Indexed()]
    deleted_at: datetime | None = None
    updated_at: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None


def tasks_of(client: bsonic.Client) -> TaskRepository:
    return cast("TaskRepository", client.model(Task))  # type checkers see Repository[Task]


async def rename(client: bsonic.Client, task_id: bsonic.ObjectId, title: str, seen_version: str) -> Task:
    """Only if nobody wrote the task since the client read it: the 409 is ConditionalCheckFailedError."""
    if await tasks_of(client).get(task_id) is None:  # a write by id has no soft-delete filter: ask first
        raise LookupError("no such task")  # in FastAPI: HTTPException(404)
    updated = await tasks_of(client).update(
        task_id, bsonic.attr(Task.title).set(title), condition=bsonic.attr(Task.version) == seen_version
    )
    assert updated is not None
    return updated


async def move(client: bsonic.Client, task: Task, target: Project) -> None:
    async with client.transaction() as tx:  # a replica set (the in-memory MongoDB is one)
        tx.update(task, bsonic.attr(Task.project).set(bsonic.Ref(target)))  # task is refreshed on commit


await client.ensure_indexes(Project, Task)
inbox = await Project.create(client, name="Inbox")
archive = await Project.create(client, name="Archive")
task = await Task.create(client, title="Write docs", project=bsonic.Ref(inbox))

seen = task.version
assert seen is not None
task = await rename(client, task.id, "Write the docs", seen)
try:
    await rename(client, task.id, "Too late", seen)  # the client's copy is stale
except bsonic.ConditionalCheckFailedError:
    pass  # HTTP 409

await move(client, task, archive)
assert task.project == bsonic.Ref(archive)

await tasks_of(client).update(task, bsonic.attr(Task.deleted_at).set(datetime.now(UTC)))  # the soft delete
assert await Task.get(client, task.id) is None and await Task.find(client).count() == 0
assert await tasks_of(client).with_deleted().count() == 1
try:
    await rename(client, task.id, "Edit of a deleted task", task.version or "")
except LookupError:
    pass  # HTTP 404
else:
    raise AssertionError("the edit of a deleted task went through")

await client.model(Project).delete(archive.id)  # the delete rule: the project's tasks go, deleted or not
assert await tasks_of(client).with_deleted().count() == 0
```

### Filters from query parameters, pages, and a job claim

A request value reaches MongoDB only through a typed path: it is compared with `$eq` or escaped
(`contains_text()` matches the text, never a regular expression), and a dict is refused. So
`?status[$ne]=x` names a parameter the handler does not declare, which FastAPI ignores (the filter is not applied, and no operator is built), a dict as the value of `status` is a 422, and `?q=.*` finds titles that contain `.*`. Declare each
parameter's type in the handler (a `Literal` for status, `bsonic.ObjectId` for an id, a maximum
length for the text): FastAPI refuses the rest before bsonic sees it. A cursor that came in a
request is input too: `after()` raises `bsonic.InvalidCursorError` (a `ValueError`) for one that is
not a page's, and the cursor can move the page but never change the filter.

`find_one_and_update()` with a `sort` claims the next job atomically: two workers never get the
same one. It is a write by filter, so a soft-delete `repository=` does not filter it: put the
marker in the claim's condition (`attr(Task.deleted_at) == None`), or the queue hands out deleted
tasks.

<!-- check: alone -->
```python
from datetime import UTC, datetime
from typing import Literal

import bsonic
from bsonic import Attr, field

type Status = Literal["todo", "doing", "done"]


class Task(bsonic.Model, collection="tasks"):
    title: Attr[str] = field(min_length=1)
    status: Attr[Status] = field(default="todo")
    assignee: Attr[bsonic.ObjectId | None] = field(default=None)
    created_at: Attr[datetime] = bsonic.created_at()


def conditions(status: Status | None, assignee: bsonic.ObjectId | None, q: str | None) -> list[bsonic.Condition]:
    found: list[bsonic.Condition] = []
    if status is not None:
        found.append(Task.status == status)
    if assignee is not None:
        found.append(Task.assignee == assignee)
    if q:
        found.append(Task.title.contains_text(q, ignore_case=True))  # text, never a regex
    return found


async def list_tasks(
    client: bsonic.Client, status: Status | None, assignee: bsonic.ObjectId | None, q: str | None, cursor: str | None
) -> tuple[list[Task], str | None]:
    query = Task.find(client, *conditions(status, assignee, q)).sort(Task.created_at.asc()).page_size(20)
    try:
        page = await query.after(cursor).page()  # after(None) starts from the first page
    except bsonic.InvalidCursorError:
        raise LookupError("bad cursor") from None  # in FastAPI: raise HTTPException(400, "bad cursor")
    return page.items, page.cursor  # the _id is added to the sort as a tie-break: the order is total


class Job(bsonic.Model, collection="jobs"):
    kind: Attr[str]
    state: Attr[Literal["queued", "running", "done"]] = field(default="queued", index=True)
    queued_at: Attr[datetime] = field(default_factory=lambda: datetime.now(UTC))
    worker: Attr[str | None] = field(default=None)


async def claim(client: bsonic.Client, worker: str) -> Job | None:
    return await client.model(Job).find_one_and_update(
        Job.state == "queued", Job.state.set("running"), Job.worker.set(worker), sort=Job.queued_at.asc()
    )


await client.ensure_indexes(Task, Job)
for title in ("Write docs", "Fix the build", "Plan the release"):
    await Task.create(client, title=title)
items, cursor = await list_tasks(client, None, None, "THE", None)  # case-insensitive text search
assert [item.title for item in items] == ["Fix the build", "Plan the release"] and cursor is None
assert await list_tasks(client, "todo", None, ".*", None) == ([], None)  # a regex is text
try:
    await list_tasks(client, None, None, None, "not-a-cursor")
except LookupError:
    pass

await Job.create(client, kind="email")
await Job.create(client, kind="report")
first, second, third = await claim(client, "a"), await claim(client, "b"), await claim(client, "c")
assert first is not None and second is not None and third is None and first.id != second.id
```

### GridFS in a request handler

`bucket.upload(name, data, metadata=...)` stores a file (bytes, a file object or an async
iterable) and returns its id. A download is streamed and opens lazily: `async with
bucket.download(id) as download` opens it and closes it at the end of the block, so read the body
inside the block, or call `await download.open()` (it returns the `GridFSFile`: filename, length,
metadata) and iterate it yourself where the response streams, closing it in a `finally`. A missing file
raises `bsonic.GridFSFileNotFoundError` (a `DocumentNotFoundError`: answer 404). A handler that
receives the file as `UploadFile` needs `python-multipart` installed (FastAPI fails at start-up
without it); `await request.body()` with the name in the query string needs nothing.

<!-- check: alone -->
```python
import bsonic


async def attach(client: bsonic.Client, task_id: bsonic.ObjectId, name: str, data: bytes) -> bsonic.ObjectId:
    return await client.gridfs("attachments").upload(name, data, metadata={"task": task_id})


async def read_attachment(client: bsonic.Client, task_id: bsonic.ObjectId, file_id: bsonic.ObjectId) -> bytes:
    try:
        async with client.gridfs("attachments").download(file_id) as download:
            if (download.file.metadata or {}).get("task") != task_id:  # a file of another task: not found
                raise bsonic.GridFSFileNotFoundError("no such attachment")
            return await download.read()
    except bsonic.GridFSFileNotFoundError:
        raise LookupError("no such attachment") from None  # in FastAPI: raise HTTPException(404, ...)


task_id = bsonic.ObjectId()
file_id = await attach(client, task_id, "notes.txt", b"hello")
assert await read_attachment(client, task_id, file_id) == b"hello"
```

### An audit log

Hooks of the client (`client.hook()`, section 3) keep an audit log without touching the models.
They see writes of instances only, so the handler that deletes reads the document and deletes the
instance (`await (await docs.get_or_raise(doc_id)).delete()`, or `docs.delete(instance)`): a delete
by id (`docs.delete(doc_id)`) or by filter, and the documents a delete rule deletes or changes, run
no hook and write no entry. Before a delete that cascades, read the ids of the documents it will
delete and write their entries yourself (as section 12 reads the ids of their files). An import
skips the log with `without_hooks()`.

<!-- check: alone -->
```python
from datetime import datetime
from typing import Any

import bsonic
from bsonic import Attr, field


class Doc(bsonic.Model, collection="docs"):
    title: Attr[str]


class AuditEntry(bsonic.Model, collection="audit"):
    operation: Attr[str]  # "create", "save", "update", "delete", ...
    model: Attr[str]
    target: Attr[Any]  # the id of the document written
    at: Attr[datetime] = bsonic.created_at()


@client.hook("after_save", Doc)  # create, put and save
@client.hook("after_update", Doc)
@client.hook("after_delete", Doc)
async def audit(doc: Doc, context: bsonic.HookContext) -> None:
    entries = (context.session or context.client).model(AuditEntry)  # in session.run_transaction(), if any
    await entries.create(AuditEntry(operation=context.operation, model=context.model.__name__, target=doc.id))


docs = client.model(Doc)
doc = await Doc.create(client, title="Plan")  # an entry
await (await docs.get_or_raise(doc.id)).delete()  # an entry: the instance is deleted
other = await Doc.create(client, title="Draft")  # an entry
await docs.delete(other.id)  # by id: no hook runs, no entry
await docs.without_hooks().batch_create([Doc(title=f"Imported {n}") for n in range(3)])  # no entries
assert [entry.operation for entry in await AuditEntry.find(client).sort(AuditEntry.id).all()] == [
    "create",
    "delete",
    "create",
]
```

The hook writes its entry in the write's transaction only where it has the session: a write
through `session.model(...)` in `session.run_transaction()` (`context.session`). In a
`client.transaction()` block, and in a batch writer, the `after_*` hooks run after the commit,
outside the transaction, with `context.session` `None`: the entry is a write of its own. A request
cancelled between the two (the client went away), an entry that fails, or a process that dies then
leaves a committed document without its entry; and an error the hook raises comes after the
commit: the document was written, so a handler must not answer as if it failed (a client that
retries would write it twice). Where every entry must commit with its document, write the entry in
the transaction: in a `client.transaction()` block, register it yourself and skip the hook for
that write, or write through `session.run_transaction()` and `session.model(...)`, whose hook gets
the session:

<!-- check: continues -->
```python
plan = Doc(title="Budget")
async with client.transaction() as tx:
    with tx.without_hooks("audit"):  # the entry below takes the hook's place, in the transaction
        tx.create(plan)
    tx.create(AuditEntry(operation="create", model="Doc", target=plan.id))


async def create_draft(session: bsonic.Session) -> None:
    await session.model(Doc).create(Doc(title="Draft"))  # audit() writes in the session


async with client.start_session() as session:
    await session.run_transaction(create_draft)  # the document and its entry, or neither
assert await AuditEntry.find(client).count() == 5
```

### FastAPI: the client, and tests that need no server

One `bsonic.Client` for the process, created in the lifespan and handed to handlers by a
dependency; `app.state` holds it. A `with bsonic.use(client):` block around the lifespan's `yield`
does **not** reach the handlers (each request runs in a task of its own): pass the client, or call
`bsonic.set_default_client(client)` in the lifespan and `set_default_client(None)` before it closes.

```python
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request

import bsonic


def get_client(request: Request) -> bsonic.Client:
    found: bsonic.Client = request.app.state.client
    return found


type Db = Annotated[bsonic.Client, Depends(get_client)]


def create_app(client: bsonic.Client | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        if client is not None:  # tests: the plugin's in-memory client, which it closes
            yield
            return
        async with bsonic.Client(os.environ["MONGODB_URI"]) as own:
            await own.ensure_indexes()  # every model declared; or run it as a deployment step
            app.state.client = own
            yield

    app = FastAPI(lifespan=lifespan)
    if client is not None:
        app.state.client = client  # at once: httpx's ASGITransport does not run the lifespan

    @app.get("/tasks/{task_id}")
    async def read_task(task_id: bsonic.ObjectId, db: Db) -> Task:
        task = await Task.get(db, task_id)
        if task is None:
            raise HTTPException(404, "no such task")
        return task

    return app
```

`get_client` and `Db` are at module level, and take the client from `request.app.state`, so they
need nothing from `create_app`. Keep them there: in a module with `from __future__ import
annotations`, FastAPI resolves a handler's annotations in the module's globals, so a dependency
function or an alias defined inside `create_app` is not found, whether the signature says `db: Db`
or `db: Annotated[bsonic.Client, Depends(get_client)]`. FastAPI then takes `db` for a required
query parameter, and every route answers 422 (`{"loc": ["query", "db"], "msg": "Field required"}`)
with no error when the app starts; pyright and mypy accept the code. (pyright also refuses an alias
made inside a function: `Variable not allowed in type expression`.)

A test builds the app around the plugin's client. `httpx.ASGITransport` does not run the
lifespan (hence `create_app(client)` sets the client at once); the handlers then run in the test's
own task, where `bsonic_use` is active, so a test passes even where the application forgot to pass
or set a client: the application passes it explicitly, as above.

```python
import httpx
import pytest

import bsonic


@pytest.fixture
async def api(bsonic_client: bsonic.Client) -> AsyncGenerator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(bsonic_client))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def test_missing_task_is_404(api: httpx.AsyncClient) -> None:
    assert (await api.get(f"/tasks/{bsonic.ObjectId()}")).status_code == 404
```

### GraphQL: tasks with their projects, one query for all of the projects

`bsonic.strawberry.type()` and `input()` take `PydanticModel`s only. `refs=` writes the resolver
of a reference field for you (`type(model=Task, refs={"project": ProjectType})` with `ProjectType`
made by `type(model=Project)`; `bsonic guide web-applications#with-references`), and a native
target takes a Strawberry type written by hand and the function that builds it from the document
(`refs={"project": (ProjectType, project_type)}`). Below, the resolver is written by hand, which
shows what `refs=` does.

In Strawberry, give the type the reference as a private field and a resolver under another name
(a resolver called like the private field fails with `PrivateStrawberryFieldError: Field project
on type TaskType cannot be both private and a strawberry.field`); `strawberry.auto` fails on a
`Ref` on Strawberry's own decorator, and `bsonic.strawberry.type()` makes it an `ID`.
`bsonic.strawberry.ref_loader(convert, client=client)` is a DataLoader over `fetch_refs()`: build
**one per request** (in the context), and its `convert` is any function from the document to what
the resolver returns (`functools.partial(bsonic.strawberry.from_pydantic, TaskType)` for a pydantic
model, your own for a native one).
`bsonic.collect()` counts what a block sent: assert the number of reads in a test, so that an N+1
cannot come back. `from __future__ import annotations` is fine in the module that declares such
a type: `bsonic.strawberry.type()` evaluates the annotations (so `strawberry.auto` and
`strawberry.Private[...]` must be importable at the top of the module, not under `TYPE_CHECKING`;
Strawberry's own pydantic decorator would fail with that same `PrivateStrawberryFieldError`). Name the private field like the
model's field (`project`, as below) so that `from_pydantic()` fills it; under another name
(`project_ref`) it is a required argument, and
`bsonic.strawberry.from_pydantic(TaskType, task, extra={"project_ref": task.project})` gives it.

<!-- check: alone -->
```python
import strawberry
from pydantic import Field

import bsonic
import bsonic.strawberry as bsonic_strawberry


class Project(bsonic.Model, collection="projects"):
    name: bsonic.Attr[str]


class Task(bsonic.PydanticModel, collection="tasks"):
    title: str = Field(min_length=1)
    project: bsonic.Ref[Project]


@strawberry.type
class ProjectType:
    id: strawberry.ID
    name: str


def project_type(project: Project) -> ProjectType:
    return ProjectType(id=strawberry.ID(str(project.id)), name=project.name)


@bsonic_strawberry.type(model=Task)
class TaskType:
    id: strawberry.auto
    title: strawberry.auto
    project: strawberry.Private[bsonic.Ref[Project]]  # kept for the resolver, not in the schema

    @strawberry.field(name="project")  # another Python name than the private field's
    async def project_object(self, info: strawberry.Info) -> ProjectType | None:
        return await info.context["projects"].load(self.project)  # batched: one query for the request


@strawberry.type
class Query:
    @strawberry.field
    async def tasks(self, info: strawberry.Info) -> list[TaskType]:
        found = await Task.find(info.context["client"]).limit(100).all()
        return [bsonic_strawberry.from_pydantic(TaskType, task) for task in found]


schema = strawberry.Schema(Query)

inbox = await Project.create(client, name="Inbox")
for number in range(5):
    await Task.create(client, title=f"Task {number}", project=bsonic.Ref(inbox))

context = {"client": client, "projects": bsonic_strawberry.ref_loader(project_type, client=client)}  # per request
with bsonic.collect() as usage:
    result = await schema.execute("{ tasks { title project { name } } }", context_value=context)
assert result.errors is None and result.data is not None
assert [row["project"]["name"] for row in result.data["tasks"]] == ["Inbox"] * 5
assert [record.command for record in usage.records] == ["find", "find"]  # the tasks, then their projects
```

Mounting it in FastAPI (`strawberry-graphql[fastapi]`): the context getter builds the loader for
each request, and its `request` parameter is typed `Request`, or FastAPI takes it for a query
parameter (every request then answers 422):

```python
from fastapi import FastAPI, Request
from strawberry.fastapi import GraphQLRouter


async def get_context(request: Request) -> dict[str, object]:
    client: bsonic.Client = request.app.state.client
    return {"client": client, "projects": bsonic_strawberry.ref_loader(project_type, client=client)}


app = FastAPI()
app.include_router(GraphQLRouter(schema, context_getter=get_context), prefix="/graphql")
```

## 19. Limits of this release

- Alpha: the API may change in minor versions (0.x); breaking changes are listed in the changelog.
- MongoDB 7.0 and later; CPython 3.12 to 3.15. Free-threaded 3.14t and 3.15t are supported and
  tested, as Python's free-threaded build is: treat them as beta. uvloop's event loop crashed
  once on 3.15t as it closed (issue #65, fixed in 0.2.0).
- Authentication is SCRAM-SHA-256 and SCRAM-SHA-1 (on MongoDB 9.0, a user outside `admin` with
  SCRAM-SHA-1 credentials alone needs `authMechanism=SCRAM-SHA-1`), MONGODB-X509 (with no user named: the
  server takes it from the client certificate), PLAIN (LDAP) or MONGODB-OIDC on
  Kubernetes (`ENVIRONMENT:k8s`). The driver is built without MONGODB-AWS, GSSAPI (Kerberos) and
  Azure or GCP OIDC authentication, SOCKS5 proxies, password-protected client certificate keys
  and zstd compression: a connection string that asks for one fails at the first operation with
  `ConfigurationError`, which says what to use instead. TLS uses rustls, which does not
  take `tlsAllowInvalidHostnames` (it always checks the host) or `tlsDisableOCSPEndpointCheck` (it
  contacts no OCSP endpoint): both are refused by name.
- No client-side field level encryption or queryable encryption.
