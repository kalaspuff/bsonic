# Constraints and concurrency

MongoDB guarantees three things that applications build their invariants on: a unique index refuses
a second document with the same value, a write to one document is atomic (including its
conditions), and several documents change together only in a transaction. bsonic turns the first
two into declarations on models and checks on writes, so that most code needs no transaction and
no read-modify-write.

The page's snippets share one program:

<!-- check -->
```python
from collections.abc import Callable
from datetime import datetime

import bsonic
from bsonic import Attr, field


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))  # unique, compared in lower case
    handle: Attr[str | None] = field(default=None, unique=True)  # unique among those who have one
    org_id: Attr[bsonic.ObjectId] = field(immutable=True)  # never changes once stored
    number: Attr[int]
    name: Attr[str] = field(default="")

    number_per_org = bsonic.Index("org_id", "number", unique=True)  # unique together


class Order(bsonic.Model, collection="orders"):
    id: Attr[str] = bsonic.id_field()  # a key the client chooses (an idempotency key): required
    sku: Attr[str] = field(immutable=True)
    quantity: Attr[int] = field(ge=1)
    status: Attr[str] = field(default="placed")
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()  # replaced by every write: optimistic locking


class Wallet(bsonic.Model, collection="wallets"):
    balance: Attr[int] = field(default=0, ge=0)  # the bound is checked by the server, in the write
    version: Attr[str] = bsonic.version()


class Window(bsonic.Model, collection="rate_windows"):
    id: Attr[str] = bsonic.id_field()  # "<caller>:<minute>"
    calls: Attr[int] = field(default=0, ge=0, le=3)  # three calls per window
```

## Unique values

`field(unique=True)` declares a unique index on the field, `bsonic.Index(..., unique=True)` one over
several, and `client.ensure_indexes(Member)` creates them: run it as a deployment step (see
Deployment (`bsonic guide deployment`)), since a unique field without its index checks nothing. Every write of the model that
meets the index raises `UniqueConstraintError`; it names the fields and the index, and keeps the
value in an attribute, out of the message:

<!-- check -->
```python
await client.ensure_indexes(Member)
org = bsonic.ObjectId()
ada = await Member.create(client, email="Ada@Example.com", org_id=org, number=1)  # stored in lower case

try:
    await Member.create(client, email="ada@example.com", org_id=org, number=2)
except bsonic.UniqueConstraintError as error:
    assert error.field == "email" and error.fields == ("email",)  # the model's field names
    assert error.index == "email_1"
    assert error.value == "ada@example.com"  # in an attribute: it may be personal data
```

- **Branch on the error's attributes, never on its message text.** Messages are written for
  people, change between versions, and differ between MongoDB's own: `error.field`, `.fields`,
  `.index` and `.value` are the interface. An API maps them to a response of its own
  (`{"detail": "email is taken"}`), as Web applications (`bsonic guide web-applications`) shows. The error is a
  `ConditionalCheckFailedError` (a `bsonic.ServerError`) and keeps the server's code 11000.
- **Collections of dicts** raise `bsonic.DuplicateKeyError` (`.index_name`, `.key_pattern`,
  `.key_value`, which the server's reply gives for updates but not for inserts), a different class:
  catch the one of the API you call. Never search the message for the index or the value.
- **Check-then-insert is a race.** `if not await exists(email): create(...)` lets two requests that
  pass the check both insert; with the unique index, one of them raises. Write the insert, handle the
  error. For "the one with this email, created if it is not there" use `get_or_create()`
  (`await members.get_or_create(Member.email == email, org_id=org, number=3)`), which races safely
  because it needs equality on the fields of a unique index.
- **Optional unique fields** (`handle` above) let any number of documents lack a value: bsonic
  gives the index a partial filter. A unique index counts every document of the collection,
  deleted-by-flag ones too: scope it with a partial filter (soft deletes (`bsonic guide patterns#soft-deletes`)).
- **A new unique index on existing data** is refused if two documents already hold a value
  (the index build fails with `bsonic.DuplicateKeyError`; `IndexConflictError` is for an index of the same name that differs): find the duplicates
  (an aggregation (`bsonic guide aggregation`) that groups by the field and keeps the groups of two or more)
  and fix them first.
- Unique means unique in **one collection** (and, in a sharded one, an index that contains the
  shard key): MongoDB has no constraint across collections. A rule across collections is a
  transaction, or a document that holds the rule (a collection of reservations whose `id` is the thing
  to reserve).

## Versions: optimistic locking

A model with `bsonic.version()` has a token that every write replaces. `save()`, `update()` and
`delete()` of an instance send the version the instance was read with, so a write based on stale
data is refused instead of overwriting a newer one. Partial instances (`only()`, `exclude()`)
always read the version, so their `save()` is checked as well:

<!-- check -->
```python
order = await Order.create(client, id="order-1", sku="tea", quantity=2)
first = await client.model(Order).get_or_raise("order-1")
second = await client.model(Order).get_or_raise("order-1")

first.quantity = 3
await first.save()  # sends {"$set": {"quantity": 3}} for the version it read

second.status = "cancelled"
try:
    await second.save()  # another writer wrote since second was read
except bsonic.VersionConflictError as error:
    assert error.expected_version != first.version  # error.document is the stored document
    await second.refresh()  # read it again, apply the change again, write again
    second.status = "cancelled"
    await second.save()
```

The pattern is always the same: read, change, write; on `VersionConflictError`, `refresh()`, change
again and write again. Wrap it where the change is a function of the data:

<!-- check -->
```python
async def change(order: Order, apply: Callable[[Order], None], attempts: int = 5) -> Order:
    for _ in range(attempts):
        apply(order)
        try:
            return await order.save()
        except bsonic.VersionConflictError:
            await order.refresh()  # what the other writer wrote; the change is applied to it
    raise RuntimeError("the order keeps changing: giving up")  # or answer 409


def pack(order: Order) -> None:
    order.status = "packed"


await change(second, pack)
```

- **`save()` sends only what changed**, so two writers that changed different fields would not
  overwrite each other without a version, but the version is what tells that a write was based on
  data that has changed (a status moved on, a total that must follow its lines). A list, dict or
  set is one field, though: an unversioned `save()` replaces it whole, so two writers that each
  append to the same list lose one of the appends (the later write brings its own copy of the
  list). Declare `bsonic.version()` to have the second `save()` refused with `VersionConflictError`,
  or add with an atomic update (`update(order, Order.lines.append([line]))`), which sends the
  append alone.
- **The version goes to clients too**: an API returns `order.version` as the `ETag`, takes it back
  in `If-Match`, and compares it with the stored one before it writes: a different one is a 412,
  and a version that changes between the check and the `save()` raises `VersionConflictError`.
  The token is opaque text: compare it, never parse it.
- For a number that many writers change, a read-modify-write with versions retries under
  contention: use an atomic update (`increment()`, below).
- `put()` replaces the whole document without checking the version; `create()` of an id that exists
  raises `DocumentAlreadyExistsError`.

## Conditions as business rules

`condition=` of `save()`, `update()` and `delete()` is a condition on the stored document that the
server checks in the same atomic write. When it does not hold, nothing changes and the write raises
`ConditionalCheckFailedError`, with the document as stored in `.document`. The rule and the write
cannot be separated by another writer, which no read before the write can promise:

<!-- check -->
```python
wallets = client.model(Wallet)
wallet = await wallets.create(Wallet(balance=100))

# Never overdraw: the bound of the field refuses a decrement below zero, in the write itself.
await wallet.decrement(Wallet.balance, 30)
try:
    await wallet.decrement(Wallet.balance, 100)
except bsonic.ValidationError:  # Wallet.balance: would be below its bound ge=0
    pass

# State machines: only move forward.
FORWARD = {"placed": ["packed", "cancelled"], "packed": ["shipped"]}


async def move(order: Order, to: str) -> Order:
    allowed = [state for state, nexts in FORWARD.items() if to in nexts]
    return await order.update(Order.status.set(to), condition=Order.status.is_in(allowed))


try:
    await move(second, "placed")  # nothing moves to "placed"
except bsonic.ConditionalCheckFailedError as error:
    assert error.document is not None  # the stored order: its status says why


# Rate limiting: a counter per window; the bound of `calls` (le=3) refuses the fourth.
async def allow(caller: str, minute: str) -> bool:
    try:
        await client.model(Window).update(f"{caller}:{minute}", Window.calls.increment(), upsert=True)
    except bsonic.ValidationError:
        return False
    return True


assert [await allow("ip-1", "12:00") for _ in range(4)] == [True, True, True, False]
```

Prefer a bound on the field (`ge=`, `le=`, `min_length`...) for a rule that is always true of the
data, as in `Wallet.balance` and `Window.calls`: it holds for every writer of the model, with no
condition to remember, and bsonic adds it to the write as a guard. Use `condition=` for a rule of
one operation (the transition above). A request that carries a condition of its own is built from
typed conditions: see Queries and updates (`bsonic guide queries#values-from-user-input`).

**Rules across fields** (`@bsonic.validator`, a pydantic `@model_validator`) are checked before
`create()`, `save()` and `put()`, which hold the whole document, and before an `update()` of an
instance whose actions all set or remove fields: bsonic runs them on the instance with those values
applied, as `save()` would (and, for an upsert, with its `set_on_insert()` values as the insert
would store them), and a refusal raises `ValidationError` and sends nothing (in a batch or a
transaction too). They see the instance's view of the document; another writer's change since it
was read is the version check's and `condition=`'s to catch. **The other updates are applied
without them**, since the server computes what they store: increments, appends and the other
actions (alone or next to a `set()`), pipelines, and the writes by id or filter (`update(id, ...)`,
`update_many()`, `find_one_and_update()`). Such an update that breaks a rule is applied, and on a
pydantic model the document it returned then fails to read: the `DocumentDecodeError` says that the
update *was* applied, so do not send it again. For a rule that those writes must keep, put it in
`condition=` as the transition above does (a state that needs a field set is a condition on that
field), or change the instance and `save()` it, which runs the validators.

Windows of the counter above stay behind: add a TTL field (`bsonic.ttl()`) so that MongoDB removes
them (Modeling (`bsonic guide modeling#indexes`)).

## Immutable fields

`field(immutable=True)` fixes a value once stored: assigning a different value and saving, or an
update action that changes it, is refused (`ValueError`, naming the field) before anything is sent.
Use it for what other documents depend on: owners, tenant ids, kinds, creation facts. A shard key's
fields are immutable too. The check is bsonic's: other programs that write the collection are not
bound by it, so the rule is as strong as the programs that go through the model.

<!-- check -->
```python
order = await client.model(Order).get_or_raise("order-1")
order.sku = "coffee"
try:
    await order.save()
except ValueError as error:
    assert "immutable" in str(error)  # a rule of the model, refused before any request
order = await order.refresh()
```

## Idempotency

A request that is sent twice (a client that retried, a proxy, a message delivered twice) must
change the data once. Give the operation a key that the caller chooses, store it as the **id** or
under a **unique index**, and let the database refuse the second:

<!-- check -->
```python
async def place_order(client: bsonic.Client, key: str, sku: str, quantity: int) -> tuple[Order, bool]:
    """Creates the order of this idempotency key, or returns the one that exists; True when created."""
    try:
        return await Order.create(client, id=key, sku=sku, quantity=quantity), True
    except bsonic.DocumentAlreadyExistsError:
        existing = await client.model(Order).get_or_raise(key)
        if (existing.sku, existing.quantity) != (sku, quantity):
            raise ValueError("this key was used for another order") from None  # a client bug: answer 422
        return existing, False  # the same request again: answer as before


_, created = await place_order(client, "key-1", "tea", 2)
_, again = await place_order(client, "key-1", "tea", 2)
assert created and not again
```

- A key on the **id** (`id: Attr[str] = bsonic.id_field()`) needs no extra index; a key in another
  field takes `field(unique=True)` and `UniqueConstraintError`. Keys scoped to a caller are a
  compound unique index (`bsonic.Index("caller", "key", unique=True)`).
- **Unknown outcomes.** A write that raises `WriteOutcomeUnknownError` (the connection broke after
  the request left) may have been applied. An instance remembers the write: on a versioned model, calling the
  same `create()`, `save()` or `update()` again reads the document first and does not send what was
  applied (a repeated increment included); `put()` and an unconditional `save()` of an unversioned
  model are sent again (they write the same values), and an unversioned `update()` raises
  `WriteOutcomeUnknownError` again until `refresh()`. Errors and
  retries (`bsonic guide errors-and-retries#writes-whose-outcome-is-unknown`) has the rules; a write that must
  apply once needs a version or an idempotency key.
- **Increments** of a document you did not read (`update(id, ...)`, `find_one_and_update()`) are not
  idempotent: sent twice they add twice. Make them idempotent with a
  document that records what was applied (a unique `(event_id)` in a collection of processed events,
  created in the same [transaction](#when-a-transaction-is-needed) as the increment).
- The driver retries a read, and a write where MongoDB makes it safe, once after a network error
  or a failover; bsonic retries nothing else, and never runs your code again outside a
  transaction's function (Errors and retries (`bsonic guide errors-and-retries#what-bsonic-retries`)). What
  to repeat after an error is the application's decision, and a key makes repeating safe.

## When a transaction is needed

A write to one document is atomic in MongoDB: another reader sees the document before or after it,
never half of it, and a conditional write checks and writes in one step. Everything the sections
above do is a single-document write:

| What you do | Single write | Transaction |
| --- | --- | --- |
| Insert a document, with its unique values | `create()` | not needed |
| Change fields of a document, if nobody else did | `save()` with a version | not needed |
| Add to a number, bounded | `increment()` with a bound | not needed |
| Move a document to the next state | `update(condition=...)` | not needed |
| Claim a job | `find_one_and_update()` | not needed |
| Write an embedded list inside a document | any write of it | not needed: it is one document |
| Change two or more documents so that both or neither change (a transfer) | no | `client.transaction()` |
| Decide from a read of several documents and write several | no | `client.run_transaction(function)` |
| A migration that records itself with its changes | no | patterns (`bsonic guide patterns#migrations-that-run-once`) |

Applications that come from a relational database, or from an ODM that opens a transaction around
every `save()`, often do the same here. They need not: `save()` of one document is one atomic
write that checks its version, hooks and validators run before it, and the unique indexes are
enforced by the same write. A transaction around it adds a round trip for `startTransaction` and one
for the commit, holds locks that make concurrent writers conflict (and retry), has a time limit,
and needs a replica set or a sharded cluster, none of which buys a guarantee that the single
write did not have. Open one where the table says so: Transactions and
sessions (`bsonic guide transactions-and-sessions`).

<!-- check -->
```python
source = await wallets.create(Wallet(balance=50))
target = await wallets.create(Wallet(balance=0))
async with client.transaction() as tx:  # two documents that must change together
    tx.update(source, Wallet.balance.decrement(20))  # bound: not below zero, or the whole thing is canceled
    tx.update(target, Wallet.balance.increment(20))
```

A model's design can often avoid the second document: money and counters kept as one document
per account, an order with its lines as an embedded list, a project's membership as an array that
`add()` changes atomically. One document is one atomic write, with all of its limits (16 MB,
growing arrays: see Deployment (`bsonic guide deployment#limits-to-design-for`)).
