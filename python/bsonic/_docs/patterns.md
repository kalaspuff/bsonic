# Application patterns

Patterns that real applications build on bsonic: migrations that run once, a job queue in a
collection, soft deletes, filters of the caller and tenants, sequences, counters and read models, caches, and
data that changes shape. Each one is a few lines of the operations in the other guides; the
reasons are the point of this page: what makes the pattern safe when several processes run it at
once.

The page's snippets share one program: the models of each section are declared where they first
appear.

<!-- check -->
```python
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, cast

import bsonic
from bsonic import Attr, field
```

## Migrations that run once

Data migrations at startup (a backfill, a new field's default, an index you create yourself) run in
every process that starts, and several start together: a deployment of ten workers starts ten
copies. Record each migration in a collection under a **unique name**, and record it in the same
**transaction** as the migration's writes: the process that records the name owns the migration,
and every other one is refused by the unique index.

<!-- check -->
```python
from collections.abc import Awaitable, Callable


class Migration(bsonic.Model, collection="migrations"):
    name: Attr[str] = field(unique=True)
    applied_at: Attr[datetime] = bsonic.created_at()


class Settings(bsonic.Model, collection="settings"):
    key: Attr[str] = field(unique=True)
    value: Attr[str]


async def run_once(client: bsonic.Client, name: str, migration: Callable[[bsonic.Session], Awaitable[None]]) -> bool:
    """Runs ``migration`` unless another process did or is doing it; True when this call ran it."""

    async def apply(session: bsonic.Session) -> None:
        await Migration.create(session, name=name)  # the unique name: one process gets past this
        await migration(session)  # its writes commit with the record, or none does

    try:
        await client.run_transaction(apply)
    except bsonic.UniqueConstraintError:
        return False  # applied before, or by a process that committed first
    return True


async def backfill_settings(session: bsonic.Session) -> None:
    await Settings.create(session, key="theme", value="light")


await client.ensure_indexes(Migration, Settings)  # the unique index must exist before the first run
assert await run_once(client, "2026-12-05-default-theme", backfill_settings)
assert not await run_once(client, "2026-12-05-default-theme", backfill_settings)  # recorded: skipped
```

Why this is safe for concurrent starts:

- Two processes that start the same migration at once conflict in the transaction: the one that
  commits first wins, and the other either meets a write conflict, which `run_transaction()`
  retries (and then finds the name taken), or the unique index refuses its record directly. Either
  way it raises `UniqueConstraintError` and its writes are never committed.
- A migration that fails (it raises) aborts the transaction: no record, so the next start runs it
  again. `run_transaction()` also runs the function again after a transient transaction error:
  the function may run more than once, so keep it to writes through the session, and do side
  effects (calls to other systems, files) outside it.
- Create the index with `ensure_indexes()` before the first run, as every unique field's index; a
  collection with no unique index records the same name twice.
- Name migrations for what they do and when (`"2026-12-05-default-theme"`), and never change one
  that has run: write a new one.
- Transactions need a replica set or a sharded cluster (a single-node replica set will do for
  development), have a time limit (60 s by default on the server) and a size limit; a migration of
  millions of documents does not fit. For one that does not, record the name first (`create()`, the
  unique index again), write it so that running it twice is harmless (`update_many()` with a filter
  that only matches what is left to do), and record its end in another field of the record:
  a crashed run is resumed by the next start.

## A job queue in MongoDB

A collection can be a queue when the claim is one atomic write: `find_one_and_update()` finds the
oldest job that is due, marks it as claimed and returns it, so two workers never get the same job.
A claim carries a **lease**: the time until which the worker owns the job. A worker that crashes
stops renewing its lease, and the job becomes due again.

<!-- check -->
```python
class Job(bsonic.Model, collection="jobs"):
    kind: Attr[str]
    payload: Attr[dict[str, str]] = field(default_factory=dict)
    status: Attr[str] = field(default="queued")  # queued, running, done, failed
    run_at: Attr[datetime] = field(default_factory=lambda: datetime.now(UTC))
    worker: Attr[str | None] = field(default=None)
    lease_expires: Attr[datetime | None] = field(default=None)
    attempts: Attr[int] = field(default=0)
    version: Attr[str] = bsonic.version()

    by_due = bsonic.Index("status", "run_at")  # what the claim reads


async def claim(client: bsonic.Client, worker: str, lease: timedelta = timedelta(minutes=5)) -> Job | None:
    now = datetime.now(UTC)
    due = (Job.status == "queued") & (Job.run_at <= now)
    abandoned = (Job.status == "running") & (Job.lease_expires <= now)  # its worker stopped renewing
    return await client.model(Job).find_one_and_update(
        due | abandoned,
        Job.status.set("running"),
        Job.worker.set(worker),
        Job.lease_expires.set(now + lease),
        Job.attempts.increment(),
        sort=Job.run_at,  # the oldest first
    )
```

The worker runs the job, and writes its outcome with a **compare-and-set**: `condition=` makes the
write apply only while the job is still the worker's, so a worker whose lease ran out (and whose job
another worker took) cannot overwrite the new owner's state. A write that does not meet its
condition raises `ConditionalCheckFailedError` and changes nothing:

<!-- check-setup
await client.ensure_indexes(Job)
await Job.create(client, kind="email", payload={"to": "ada@example.com"})
await Job.create(client, kind="report", run_at=datetime.now(UTC) + timedelta(hours=1))
-->
<!-- check -->
```python
async def work(client: bsonic.Client, worker: str) -> bool:
    job = await claim(client, worker)
    if job is None:
        return False  # nothing due: sleep, then ask again
    try:
        ...  # do the work: it may run twice (a lost lease), so make it idempotent
    except Exception:
        # back to the queue, a minute later, if it has attempts left
        retry = Job.status.set("queued" if job.attempts < 5 else "failed")
        try:
            await job.update(
                retry, Job.run_at.set(datetime.now(UTC) + timedelta(minutes=1)), condition=Job.worker == worker
            )
        except bsonic.ConditionalCheckFailedError:
            pass  # the lease ran out and another worker took the job: it is theirs now
        return True
    try:
        await job.update(Job.status.set("done"), condition=Job.worker == worker)  # still mine?
    except bsonic.ConditionalCheckFailedError:
        pass  # the lease ran out and another worker took the job: it is theirs now
    return True


assert await work(client, "worker-1")  # the email job
assert not await work(client, "worker-2")  # the report is not due yet
```

Renew the lease of a long job with the same condition
(`await job.update(Job.lease_expires.set(now + lease), condition=Job.worker == worker)`), well
before it ends. Things to design for:

- **At least once.** A worker may stop after the work and before it records it, so a job can run
  twice: make jobs idempotent, or record their effect under a unique key (see
  Constraints and concurrency (`bsonic guide constraints-and-concurrency#idempotency`)).
- **The clock is the worker's.** Leases compare `datetime.now()` of different machines; keep leases
  far longer than the clocks' drift (minutes, not seconds).
- **Finished jobs pile up.** Give them a TTL: `expires_at: Attr[datetime | None] =
  bsonic.ttl(default=None)`, set when the job is done, and MongoDB removes them
  (Modeling (`bsonic guide modeling#indexes`)).
- **Polling or push.** A worker with nothing due sleeps for a second or so; on a replica set, a
  change stream (`bsonic guide change-streams`) on inserts can wake it sooner. Do not tighten the poll to
  milliseconds: each poll is a query.
- **Use a real queue when you need one.** This is right for the thousands of jobs a day of an
  application that has MongoDB already, not for a pipeline that moves millions a second.

## Soft deletes

A soft delete marks a document as deleted instead of removing it, so that it can come back or be
audited. Declare the marker, and put the filter that leaves out deleted documents in one place: a
repository of your own that the model names with `repository=`, so that `Account.find()`,
`Account.get()` and `client.model(Account)` all use it, and no call site has to remember to:

<!-- check -->
```python
from typing import override


class AccountRepository(bsonic.Repository["Account"]):
    """Every read of an account leaves out the soft-deleted ones."""

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> "bsonic.Query[Account]":
        return super().find(Account.deleted == False, *conditions)  # noqa: E712

    @override
    async def get(self, id: Any, /, **shard_key: Any) -> "Account | None":
        account = await super().get(id, **shard_key)
        return None if account is not None and account.deleted else account

    async def soft_delete(self, account: "Account") -> "Account":
        return await self.update(account, Account.deleted.set(True), Account.deleted_at.set(datetime.now(UTC)))

    async def restore(self, account: "Account") -> "Account":
        return await self.update(account, Account.deleted.set(False), Account.deleted_at.set(None))


class Account(bsonic.Model, collection="accounts", repository=AccountRepository):
    email: Attr[str]
    deleted_at: Attr[datetime | None] = field(default=None)
    deleted: Attr[bool] = field(default=False)  # the index below filters on it

    # Unique among the accounts that are not deleted: a deleted account's email can be used again.
    email_of_live = bsonic.Index("email", unique=True, partial_filter=bsonic.F("deleted") == False)  # noqa: E712


await client.ensure_indexes(Account)
ada = await Account.create(client, email="ada@example.com")
accounts = client.model(Account)  # an AccountRepository at run time (type checkers see Repository[Account])
await cast("AccountRepository", accounts).soft_delete(ada)
assert await Account.get(client, ada.id) is None  # the model's own calls leave it out
assert await Account.find(client).count() == 0
again = await Account.create(client, email="ada@example.com")  # the deleted one does not hold the email
```

The repository is written before the model, so it names the model as a string
(`Repository["Account"]`, and quoted annotations unless the module has `from __future__ import
annotations`); `repository=` takes the class, which the model's subclasses inherit unless they give
their own.

- A rule in code that every query must remember is a rule that one query forgets: with
  `repository=`, the reads of the model are behind the repository's `find()` and `get()`. Reads
  that do not go through them do not have the filter: `Account.aggregate()`, `exists(id)`, `refresh()`,
  `find_one_and_update()`, `update_many()`, `delete_many()` and writes by id; use those on purpose.
- Type checkers infer `Repository[Account]` for `client.model(Account)`, not the subclass (a class
  keyword cannot tell them which repository it names); use `cast("AccountRepository", ...)`, or
  `AccountRepository(client, Account)`, for the methods of your own.
- Delete rules of references (`field(on_delete=...)` (`bsonic guide modeling#delete-rules`)) reach every stored
  document, never through the repository's `find()`: a cascade deletes soft-deleted documents for
  good, `"nullify"` and `"pull"` change them, and a soft-deleted document whose field says `"deny"`
  still refuses the delete (restored, its reference would dangle).
- A unique index counts deleted documents, so a soft-deleted account's email stays taken. The
  partial index above scopes uniqueness to the live ones (a partial filter takes equality on a
  stored value, which is why `deleted` is a boolean next to `deleted_at`).
- Aggregations, `update_many()` and `delete_many()` need the same filter; counts of "all accounts" must
  say whether they include deleted ones.
- Soft-deleted documents are personal data too: a retention job removes them for good
  (`delete_many(Account.deleted_at < cutoff)`), or a TTL index on `deleted_at` does.

## The caller's filter, and tenants

Who may see a document is a filter, and the safe form of it is a condition that the code adds to
every read and write on behalf of that caller, combined with the request's own filter (`find()` takes conditions as an AND, or `&` joins them).
The request can only narrow what the caller sees.

<!-- check -->
```python
class Note(bsonic.Model, collection="notes"):
    tenant_id: Attr[bsonic.ObjectId] = field(immutable=True)  # never changes: no write moves a note
    owner: Attr[str]
    text: Attr[str]
    shared: Attr[bool] = field(default=False)

    by_tenant = bsonic.Index("tenant_id", "owner")


class NoteRepository(bsonic.Repository[Note]):
    """The notes of one tenant, as one caller sees them: every method adds the tenant's filter."""

    def __init__(self, client: bsonic.Client, tenant_id: bsonic.ObjectId, user: str, admin: bool = False) -> None:
        super().__init__(client)
        self.tenant_id, self.user, self.admin = tenant_id, user, admin

    def visible(self) -> bsonic.Condition:
        """The notes of the tenant that this user may read."""
        tenant = Note.tenant_id == self.tenant_id
        return tenant if self.admin else tenant & ((Note.owner == self.user) | (Note.shared == True))  # noqa: E712

    def mine(self, *conditions: bsonic.Condition) -> bsonic.Query[Note]:
        return self.find(self.visible(), *conditions)

    async def get_visible(self, note_id: bsonic.ObjectId) -> Note | None:
        return await self.mine(Note.id == note_id).first()  # another tenant's id is "not found"

    def writable(self) -> bsonic.Condition:
        """What the caller may change: the tenant's notes, and of those only their own (an admin: all)."""
        tenant = Note.tenant_id == self.tenant_id
        return tenant if self.admin else tenant & (Note.owner == self.user)

    async def write(self, note: Note, *actions: bsonic.UpdateAction) -> Note:
        # the condition makes the write fail, changing nothing, unless the caller may change the note
        return await self.update(note, *actions, condition=self.writable())

    async def add(self, text: str) -> Note:
        return await self.create(Note(tenant_id=self.tenant_id, owner=self.user, text=text))  # never from a body


acme, globex = bsonic.ObjectId(), bsonic.ObjectId()
ada_notes = NoteRepository(client, acme, "ada")
bo_notes = NoteRepository(client, acme, "bo")
other = NoteRepository(client, globex, "ada")

secret = await ada_notes.add("ada's note")
assert await ada_notes.get_visible(secret.id) is not None
assert await bo_notes.get_visible(secret.id) is None  # same tenant, not shared
assert await other.get_visible(secret.id) is None  # another tenant
assert await bo_notes.mine(Note.text.contains_text("note")).all() == []
```

- Build the repository per request, from the authenticated caller, never from the request's own
  fields (it holds the caller, so it is not a `repository=` class, which the client builds once
  per model). The tenant id is set by `add()`, not read from a body.
- **Reads by id are not filtered.** `get(id)` returns whatever has that id. For documents of a
  tenant, read with `find(Note.id == id, ...)` with the caller's filter and `.first()`, as `get_visible()` does, and an id
  of another tenant is simply not found (a 404, not a 403 that confirms it exists).
- **Writes carry a rule as a condition** (what the caller may change, which can be narrower than
  what they may see: a shared note is readable by the tenant, writable by its owner): `update(..., condition=...)` and
  `delete(..., condition=...)` raise `ConditionalCheckFailedError` and change nothing for a document
  that is not the caller's. `immutable=True` on the tenant field makes moving a document between
  tenants an error, so a bug cannot do it.
- **Indexes lead with the tenant** (`Index("tenant_id", ...)`), including the unique ones
  (`Index("tenant_id", "number", unique=True)`): each tenant has its own numbers, and every query
  the tenant makes uses the index. A sharded collection takes the tenant first in its
  shard key (`bsonic guide modeling#shard-keys`).
- The same applies to **aggregations** (`.match(...)` with the caller's filter as their first stage), **change
  streams** and exports.
- When tenants must be strictly apart (regulation, noisy neighbours), give each its own database:
  `Client(collection_prefix=...)`, or a model's `database=`, or one client per tenant for
  separate deployments (`bsonic.use(client)` per request chooses it).

## Sequences

A sequence hands out numbers one after another (invoice numbers, ticket numbers: MongoEngine's
`SequenceField`). MongoDB has no sequence object, and `max(number) + 1` hands the same number to two
writers. A document per sequence and one atomic update do it: `$inc` on the document returns the number
this writer, and only this writer, got.

<!-- check -->
```python
class Sequence(bsonic.Model, collection="sequences"):
    id: Attr[str] = bsonic.id_field()  # the sequence's name
    value: Attr[int] = field(default=0)  # the last number handed out


class Invoice(bsonic.Model, collection="invoices"):
    number: Attr[int] = field(unique=True)
    customer: Attr[str]


async def next_number(client: bsonic.Client, name: str) -> int:
    counter = await client.model(Sequence).find_one_and_update(
        Sequence.id == name, Sequence.value.increment(1), upsert=True, return_document="after"
    )
    assert counter is not None  # an upsert always returns the document
    return counter.value


await client.ensure_indexes(Invoice)
assert [await next_number(client, "invoice") for _ in range(3)] == [1, 2, 3]  # the first call creates the counter
await Invoice.create(client, number=await next_number(client, "invoice"), customer="ada")  # number 4
```

`return_document="after"` is what makes the number the caller's: the document after the update,
whatever other writers did meanwhile. The first call finds no counter, and the upsert inserts it with
`$inc` applied to a missing field, which counts from 0, so it returns 1 (the field's `default` is not
used for a field that the update changes, so changing it does not move the start). To start
elsewhere, seed the counter once, when the sequence is created: `$setOnInsert` only applies when the upsert inserts, so running it again
leaves the counter alone (a start value cannot ride in `next_number()` itself: `$inc` and
`$setOnInsert` of one field conflict).

<!-- check -->
```python
await client.model(Sequence).update_many(
    Sequence.id == "ticket", Sequence.value.set_on_insert(999), upsert=True
)  # the next number is 1000
await client.model(Sequence).update_many(
    Sequence.id == "ticket", Sequence.value.set_on_insert(5), upsert=True
)  # already there: nothing changes
assert await next_number(client, "ticket") == 1000
```

Numbers can have **gaps**: the counter is incremented before the document that uses the number is
written, and nothing gives the number back if that write fails (a validation error, a crash, a
unique conflict), so a failed insert wastes one. They are also **not in commit order**: a writer
that took 7 may commit after one that took 8. For identifiers this is fine; for numbers that must
be consecutive (invoice numbers some tax rules ask for) take the number and write the document in
one **transaction**, so that an aborted transaction undoes the increment as well:

<!-- check -->
```python
async def place(session: bsonic.Session) -> Invoice:
    counter = await session.model(Sequence).find_one_and_update(
        Sequence.id == "invoice", Sequence.value.increment(1), upsert=True, return_document="after"
    )
    assert counter is not None
    return await Invoice.create(session, number=counter.value, customer="bo")


invoice = await client.run_transaction(place)
assert invoice.number == 5
```

The price is that transactions that take numbers from one counter conflict on its document, so
they run one after another (`run_transaction` retries the loser: errors and
retries (`bsonic guide errors-and-retries`)): fine for invoices, too slow for a counter that every request
touches. A transaction needs a replica set or a sharded cluster. Keep one counter document per
sequence (one per tenant, if each has its own numbers: `Sequence.id == f"invoice:{tenant}"`), and
give the number a unique index (`field(unique=True)`, as above) so that a bug that reuses one fails
instead of passing.

## Read models and counters

A read model that is a few fields of a larger document need not be a collection of its own:
`project(Summary)` reads just those fields into a smaller class, and `distinct()` and `ids()`
read the values of one field or the ids alone
(partial and shaped reads (`bsonic guide repositories#partial-and-shaped-reads`)).

A counter is a document that many requests increment, which is what an atomic update is for: the
increment is applied by the server to whatever the stored value is, so concurrent requests never
lose one. `update()` with an id and `upsert=True` creates the counter at its first increment:

<!-- check -->
```python
class Counter(bsonic.Model, collection="counters"):
    id: Attr[str] = bsonic.id_field()  # "views:2026-12-05"
    count: Attr[int] = field(default=0, ge=0)


async def count_view(client: bsonic.Client, day: str) -> int:
    counter = await client.model(Counter).update(f"views:{day}", Counter.count.increment(), upsert=True)
    return counter.count


assert await count_view(client, "2026-12-05") == 1
assert await count_view(client, "2026-12-05") == 2
```

`instance.increment(Account.logins)` does the same for a document you hold (an atomic `$inc`
that refreshes the instance), and is the right call for "likes", stock decrements with a bound
(`field(ge=0)` makes `decrement()` refuse to go below zero, and the guard is checked on the
server) and every other number two requests change: never read it, add one and `save()`.

A **read model** is a document shaped for a screen (a daily summary, a feed, an author with a post
count) that the application keeps next to the documents it is derived from. Three rules keep it
trustworthy:

- It is **derived**: nothing is stored in it that the source documents do not hold, so it can be
  deleted and rebuilt (an aggregation (`bsonic guide aggregation`) over the sources, or a loop that
  recomputes each document).
- It is **updated by atomic actions** where it counts (an `increment()` next to the write that
  causes it), and **repaired** by a periodic recount where it must be exact: two writes that are
  not in a transaction can fail apart, and a counter that drifts is better than a request that
  fails.
- Writes of source and read model that must agree go in a transaction (`bsonic guide transactions-and-sessions`)
  (`async with client.transaction() as tx:` with `tx.create(post)` and `tx.update(author_stats,
  AuthorStats.posts.increment())`).

A change stream (`bsonic guide change-streams`) on the source collection keeps a read model current from
outside the request, at least once, in the order of the writes.

## Caching instances

A cache of instances saves reads of documents that are read often and change rarely (settings,
products, plans). bsonic's hooks tell the process when its own writes change a document:
`after_save`, `after_update` and `after_delete` run after the write of an instance succeeded, and
one method stacked with the three runs after each:

<!-- check -->
```python
class Plan(bsonic.Model, collection="plans"):
    name: Attr[str]
    price: Attr[int] = field(ge=0)

    cache: ClassVar[dict[bsonic.ObjectId, "Plan"]] = {}  # not a field: ClassVar

    @bsonic.after_save
    @bsonic.after_update
    @bsonic.after_delete
    def evict(self) -> None:
        Plan.cache.pop(self.id, None)


async def plan_by_id(client: bsonic.Client, plan_id: bsonic.ObjectId) -> Plan | None:
    plan = Plan.cache.get(plan_id)
    if plan is None:
        plan = await Plan.get(client, plan_id)
        if plan is not None:
            Plan.cache[plan_id] = plan
    return plan


basic = await Plan.create(client, name="basic", price=10)
assert await plan_by_id(client, basic.id) is await plan_by_id(client, basic.id)  # the second read: no query
await basic.update(Plan.price.set(12))  # evicts it
assert (await plan_by_id(client, basic.id)).price == 12  # type: ignore[union-attr]
```

To evict only when a field that the cache holds changed, ask `bsonic.changed(self)` in `after_save`: it
lists what the save sent (every field after a `create()` or `put()`). `after_update` has no such
list (`update()` applies actions to the stored document, so `changed()` is empty there): evict
unconditionally in it.

<!-- check -->
```python
class Product(bsonic.Model, collection="cached_products"):
    name: Attr[str]
    stock: Attr[int] = field(default=0, ge=0)  # changes often, and the cache does not hold it
    price: Attr[int] = field(ge=0)

    evictions: ClassVar[list[str]] = []

    @bsonic.after_save
    def evict_when_the_listing_changed(self) -> None:
        if {"name", "price"} & bsonic.changed(self):
            Product.evictions.append(self.name)  # here: Plan.cache.pop(self.id, None) as above

    @bsonic.after_update  # no list of what changed: evict whatever the actions were
    def evict_after_update(self) -> None:
        Product.evictions.append(self.name)


widget = await Product.create(client, name="widget", price=10)  # new: every field counts
widget.stock = 7
await widget.save()  # only stock changed: nothing evicted
widget.price = 12
await widget.save()
assert Product.evictions == ["widget", "widget"]
```

What the hooks do **not** cover, and so what the design must:

- Writes **by id or filter** (`update(plan_id, ...)`, `update_many()`, `find_one_and_update()`,
  `delete_many()`) run no instance hooks: invalidate where you call them, or do not cache the
  documents they change.
- **Other processes** have caches of their own: a hook runs where the write ran. Give entries a
  time to live (a few seconds to a minute: the longest a stale read is acceptable), or evict from a
  change stream (`bsonic guide change-streams`) of the collection, which every process can read.
- A cached instance is **shared** by every request that reads it: treat it as read-only. To change
  a plan, read it again (`get()`), change that instance and `save()` it: the hook evicts the
  cached one.
- Cache what you read by **id** (a dict lookup), and do not cache queries, whose answers change
  with every write that you cannot see from a hook.
- Measure it: a read by id of a small document takes about as long as a network round trip,
  which is often shorter than what the cache's invalidation costs to get right.
  Performance (`bsonic guide performance`) has the client's own costs.

## Evolving data

Stored documents outlive the code that wrote them. The tools, from the lightest
(Modeling (`bsonic guide modeling#changing-shapes`) has the rules):

1. **A field added later** reads as its default; nothing to migrate until a query needs it.
2. **A renamed field** reads its old key with `read_names=`: deploy the rename, and documents
   move to the new key as they are saved.
3. **Anything else** is fixed when a document is read, by a method marked `@bsonic.upgrade`, which
   runs only for documents that fail to read.
4. **A background rewrite** makes the stored documents the new shape, so that queries and indexes
   see them: needed as soon as a query, a sort or an index must see the new key.

<!-- check-setup
await client.collection("people").insert_one({"full_name": "Ada", "age": "36"})
await client.collection("people").insert_one({"n": "Bo", "age": 41})
-->
<!-- check -->
```python
class Person(bsonic.Model, collection="people"):
    name: Attr[str] = field(stored_name="n", read_names=("full_name",))  # renamed from full_name
    age: Attr[int]

    @bsonic.upgrade
    @classmethod
    def ages_as_text(cls, document: dict[str, Any]) -> dict[str, Any]:
        if isinstance(document.get("age"), str):  # the first version stored ages as text
            document["age"] = int(document["age"])
        return document


async def rewrite_people(client: bsonic.Client, batch: int = 100) -> int:
    """Saves every person still stored in an old shape; how many it saved; fewer than `batch` in the last round means none is left."""
    rewritten = 0
    people = client.model(Person)
    while True:
        # the filter finds the documents stored under the old key; saved ones leave it
        old = await people.find(bsonic.F("full_name").exists()).limit(batch).all()
        for person in old:
            try:
                await person.save()  # writes the document under the new key, with the upgrade's age
            except bsonic.VersionConflictError:
                continue  # someone wrote it meanwhile, which wrote the new shape
            rewritten += 1
        if len(old) < batch:
            return rewritten


assert await rewrite_people(client) == 1
assert await client.collection("people").find_one({"full_name": {"$exists": True}}) is None
```

- Run a rewrite **after** the code that reads both shapes is deployed everywhere, in batches, and
  make it safe to stop and run again (the filter finds only what is left). It competes with the
  application for the database: add a pause between batches, and run it where reads are quiet.
- A rewrite only writes documents that need it; ones that no longer match the filter are not read
  again, so it ends. Put its filter and the check that nothing is left in the migration's record
  ([above](#migrations-that-run-once)).
- Remove `read_names=` and `@bsonic.upgrade` only when the rewrite is complete: a document that is
  still in the old shape fails to read (`DocumentDecodeError`), or is skipped if the model says
  `on_decode_error="skip"` (see Reading and writing models (`bsonic guide repositories#documents-that-do-not-fit`)).
- A new unique index on an existing collection fails if two documents already hold a value
  (it fails with `bsonic.DuplicateKeyError`): find and fix them before `ensure_indexes()`.
