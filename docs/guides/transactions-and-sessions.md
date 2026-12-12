# Transactions and sessions

A **session** orders a series of operations: a read sees the session's earlier writes. A
**transaction** applies the writes of a session together, or not at all, and its reads see one
snapshot. Transactions and snapshot reads need a replica set or a sharded cluster; for
development, a single-node replica set will do (`mongod --replSet rs0`, then `rs.initiate()`, or
`python scripts/mongodb.py serve --topology replset` in a checkout of bsonic).

bsonic has two forms of transactions, and both retry as MongoDB recommends:

* `async with client.transaction() as tx:` registers writes of model instances and checks, and
  sends them in one transaction when the block ends. bsonic retries by sending the same writes
  again, and never runs your code twice. Use it when you know what to write.
* `client.run_transaction(function)` runs an async function of a session in a transaction, and
  runs it again when MongoDB aborts it. Use it to read in the transaction and decide what to
  write. A session is accepted wherever a client is: `Account.get(session, id)`.

## Transactions of models

<!-- check-setup
from bsonic import Attr, field


class Account(bsonic.Model, collection="accounts"):
    balance: Attr[int] = field(ge=0)
    status: Attr[str] = field(default="active")
    version: Attr[str] = bsonic.version()


class Transfer(bsonic.Model, collection="transfers"):
    source: Attr[bsonic.ObjectId]
    target: Attr[bsonic.ObjectId]
    amount: Attr[int]


class InsufficientFunds(Exception):
    pass


source = await Account.create(client, balance=100)
target = await Account.create(client, balance=0)
fees = await Account.create(client, balance=0)
amount = 10
source_id, target_id = source.id, target.id
-->
<!-- check -->
```python
import bsonic

async with client.transaction() as tx:
    tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
    tx.update(target, Account.balance.increment(amount))
    tx.check(fees, Account.status == "active")  # a write: it replaces the version of fees
    tx.create(Transfer(source=source.id, target=target.id, amount=amount))
```

The block registers writes and sends nothing. When it ends without an exception, the writes go
in one transaction, which commits; a block that raises sends nothing. `await tx.commit()` does
the same without `async with`. Each method returns the transaction, so calls chain:
`await client.transaction().update(a, ...).create(b).commit()`.

| Method | What it writes |
| --- | --- |
| `tx.create(instance)` | The instance as a new document, as `Repository.create` does |
| `tx.put(instance)` | The whole instance, creating or replacing its document, as `Repository.put` does |
| `tx.save(instance, condition=...)` | What changed since it was read, as `Repository.save` does (nothing when nothing changed) |
| `tx.update(instance, *actions, condition=..., upsert=...)` | Update actions, as `Repository.update` does; `tx.update(id, *actions, model=Account)` by id |
| `tx.delete(instance, condition=..., rules=...)` | The delete, as `Repository.delete` does, with the [delete rules](modeling.md#delete-rules) of references to it; `tx.delete(id, model=Account)` by id. A document gone already is no error |
| `tx.update_many(filter, *actions, upsert=...)` | Update actions of every document that meets `filter`, as `Repository.update_many` does (no hooks, no instance); `upsert=True` inserts one document when none matches |
| `tx.delete_many(filter, rules=...)` | The delete of every document that meets `filter`, as `Repository.delete_many` does (no hooks; the delete rules too); a filter that matches nothing is no error |
| `tx.check(instance, condition)` | Nothing but a new version: the transaction commits only if the document exists, has the version the instance was read with, and meets `condition` (see [Checks](#checks)); `tx.check(id, condition, model=Account)` by id |

Each write is the write that the repository's method of the same name makes,
with the same checks, automatic fields (`created_at`, `updated_at`, `version`) and unique
indexes. Registering checks what can be checked at once (the update actions and conditions
against the model, a check's model has a version) and raises `TypeError` or `ValueError` before
anything is sent. A transaction writes each instance once, through the repository that last read
or wrote it (or `client.model()` of its class). Writes by id take the values of the model's
shard key as keywords, as the repository's methods do.

The writes by filter take their model from the paths of the filter and the actions (the narrowest
of a subclass and its bases), and `model=Post` names it for a filter that has none
(`tx.delete_many(bsonic.raw_filter({}), model=Post)`); paths of several models are refused. They
are checked as they are registered like the others, and run in order with them:

<!-- check -->
```python
async with client.transaction() as tx:
    tx.update_many(Account.status == "frozen", Account.status.set("active"))
    tx.delete_many(Transfer.amount == 0)  # transfers of nothing, in the same transaction
```

As the transaction commits, the `before_*` hooks and model validators of its writes run once, in
the order the writes were registered. The writes go in as few requests as MongoDB allows, in
order. On MongoDB 8.0 and later, consecutive writes to one database go as one `bulkWrite` command,
unless they are all inserts. Inserts alone (on every version), and every write before 8.0, go as
commands of their kinds: consecutive inserts into one collection as one `insert` command, and every
other write as a command of its own. Once the transaction committed, every instance it wrote is
bound and holds what its write left it (an updated instance is read again in the transaction, after
its writes: one read per collection), and its `after_*` hooks run: after the commit, outside the
transaction, with no session in their `context` (`context.session` is `None`). A hook's own write
(an audit entry, an outbox event) is therefore a write of its own, which a cancelled task, a
failure or a crash between the commit and the hook loses, and an error an `after_*` hook raises
comes after the commit: the transaction's writes were applied. A write that must commit with them
goes in the block (`tx.create(AuditEntry(...))`, with the hook skipped for its write by
`tx.without_hooks("audit")`); or write through `session.run_transaction()` and `session.model()`,
whose hooks get the session ([hooks of the client](repositories.md#hooks-of-the-client)). Writes registered inside
`with tx.without_hooks():` (or `tx.without_hooks("name", ...)`) skip their instances' hooks, as
[`repository.without_hooks()`](repositories.md#writes-without-hooks) does; validators, checks and
errors still apply.

**Delete rules.** The [delete rules](modeling.md#delete-rules) of the references to what
`tx.delete()` and `tx.delete_many()` delete apply in the transaction (the GridFS files that the
deleted documents [own](modeling.md#files-that-documents-own) are deleted once it commits, after
their ids are read with the delete's), once its last write was sent
(a `tx.delete_many()` that rules apply to reads the ids it deletes just before it is sent): what
they cascade to is deleted, references are set to `None` or pulled, and then each `"deny"` rule
looks for a document that still refers to what was deleted. So a transaction that deletes an
author and the contract that denies it commits, and one that leaves the contract is refused:
`TransactionCanceledError`, whose `.errors` holds the `ReferencedError` of the delete
(`"ConditionalCheckFailed"`), as is a delete whose cascades delete more documents than its
`max_cascade=` (10,000 by default; `None` for no bound). `rules=False` deletes without them.

### Checks

A transaction reads one snapshot, and MongoDB aborts it only when another writer changes a
document that it **writes** too. A document it only reads may change before the commit, and
both commit: reading `fees` and deciding from it protects nothing. So `tx.check(fees, condition)`
is a write: an update of the document's version alone, whose filter is the id, the version the
instance was read with and the condition. A writer that changes `fees` while the transaction
runs then conflicts with it, and whichever is retried sees the other's write. MongoDB's manual
locks a document in a transaction the same way, with an update that must modify it.

A check needs a model with a version (`version: Attr[str] = bsonic.version()`), and raises
`TypeError` before any request on another. It runs no hooks and leaves `updated_at` alone; once
the transaction committed, the instance gets the new version, and its other fields stay as they
were (unsaved changes too).

### When a write fails

A write whose condition or version does not hold, whose document is gone, or that a unique index
refuses aborts the transaction, and nothing is applied: `TransactionCanceledError` is raised.
`.errors` has the error of each write that failed, as the repository's method raises it, and
`.cancellation_reasons` says what each write did:

<!-- check -->
```python
try:
    async with client.transaction() as tx:
        tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
        tx.update(target, Account.balance.increment(amount))
except bsonic.TransactionCanceledError as error:
    for reason in error.cancellation_reasons:
        print(reason.index, reason.operation, reason.code, repr(reason.error))
    # 0 update Account ConditionalCheckFailed ConditionalCheckFailedError('update(): the condition does
    #   not hold for the Account document, so nothing was written (the error's .document is the
    #   document as stored)')
    # 1 update Account None None
```

| `.code` | The write |
| --- | --- |
| `"ConditionalCheckFailed"` | Matched nothing: its condition or version did not hold (`ConditionalCheckFailedError`, `VersionConflictError`), its document is gone (`DocumentNotFoundError`), or a guard of an update action refused it (`ValidationError`); or a delete that a reference's `on_delete="deny"` refused (`ReferencedError`) |
| `"DuplicateKey"` | A unique index refused it (`DocumentAlreadyExistsError`, `UniqueConstraintError`); the error keeps MongoDB's code, 11000 |
| MongoDB's code name, or `"code N"` | MongoDB refused it otherwise (document validation, say); `"code N"` (`"code 121"`) when the error has no code name, as the error of each write of MongoDB 8.0's `bulkWrite` has none |
| `"None"` | Did not fail; it was undone with the rest |
| `"NotSent"` | Came after a write that MongoDB refused, which stopped the request |

bsonic reads why a write matched nothing in the transaction, which sees what the write saw. A
write that MongoDB refused aborted the transaction, and that read goes outside it. The instances
are left as they were before the commit (their `before_*` hooks ran).

### Retries

When MongoDB aborts the transaction (`TransientTransactionError`: a write conflict, a failover),
or its commit fails with that label, bsonic sends the same writes again in a new transaction.
The block's code, the hooks and the validators do not run again: the writes were prepared once.
Retries follow the rules of [`run_transaction`](#retries-of-a-function), for up to `timeout` seconds (120 by
default), and raise `TransactionConflictError` when the transaction still conflicts then
(nothing was applied).

When the commit's outcome is unknown at the end (`WriteOutcomeUnknownError`: no answer, a
failover), the writes may have been applied. Each instance remembers its write, and its next
write reads the document first to settle it, as after a write of one document whose outcome is
unknown ([unknown outcomes](repositories.md#unknown-outcomes-and-cancelled-writes)). Cancelling
the task while the commit is in flight does the same; cancelling it before aborts the
transaction, and nothing is applied.

### Options

`client.transaction()` takes the options of `run_transaction`:

<!-- check -->
```python
async with client.transaction(timeout=30, read_concern="majority", max_commit_time=5) as tx:
    ...
```

Transactions need a replica set or a sharded cluster: on a standalone server the commit raises
`UnsupportedTopologyError`, before any hook runs when the client knows what it is connected to.

## Transactions of a function

`client.run_transaction(function)` runs an async function of the session in a transaction,
commits it, and returns what the function returned. The session goes wherever a client goes, so
models read and write in the transaction:

<!-- check -->
```python
async def transfer(session: bsonic.Session) -> Account:
    source = await Account.get(session, source_id)  # read in the transaction
    if source is None or source.balance < amount:
        raise InsufficientFunds(source_id)  # aborts the transaction, and is raised
    await source.update(Account.balance.decrement(amount))
    await session.model(Account).update(target_id, Account.balance.increment(amount))
    return source


source = await client.run_transaction(transfer, timeout=30)
```

`Account.get(session, ...)`, `Account.find(session, ...)`, `Account.aggregate(session)`,
`Account.create(session, ...)`, `session.model(Account)` and `Repository(session, Account)` give
the session's repository of the model: its reads, aggregations and writes run in the session,
and in its transaction. Instances it reads or
writes are bound to it, so that `await source.update(...)` above runs in the transaction too,
until the session ends; then they write themselves through the client's repository. An instance
read before, outside the session, takes the session as its first argument:
`await order.save(session)`, `put(session)`, `update(session, ...)`, `delete(session)` and
`refresh(session)` run in the transaction, and bind it to the session as its reads do; without
it, the write runs outside the transaction. A
repository of a session raises `ValueError` for batches in a transaction (`batch_create()`; a
batch's writes each have their own outcome, and `client.batch_writer()` writes outside any
session), and for change streams (`watch()`), which do not run in a session.

Pass the session to every model call of the function. A call without a client
(`Account.get(source_id)`) uses the [default client](repositories.md#without-passing-the-client)
of a `bsonic.use(client)` block or `bsonic.set_default_client(client)`, which is not in the
session or its transaction; `bsonic.use()` takes a client, not a session.

Writes that MongoDB refuses in the transaction raise the same errors as outside one: a unique
index (`UniqueConstraintError`), a version (`VersionConflictError`). Documents the function only
reads are not protected from other writers: `await instance.update()` without actions replaces
the version of a versioned instance, which makes a concurrent writer conflict, as a check does.
An instance written in a transaction that is then aborted holds what the write left it, which
was not applied: read it again (`refresh()`) before writing it again (its version no longer
matches, so a write raises `VersionConflictError` rather than writing over another's).

Collections take the session as `session=`:

<!-- check-setup
accounts = client["app"]["accounts"]
amount = 10
source_id, target_id = bsonic.ObjectId(), bsonic.ObjectId()
await accounts.insert_many([{"_id": source_id, "balance": 100}, {"_id": target_id, "balance": 0}])


class InsufficientFunds(Exception):
    pass
-->
<!-- check: alone -->
```python
async def transfer(session: bsonic.Session) -> int:
    source = await accounts.find_one({"_id": {"$eq": source_id}}, session=session)
    if source is None or source["balance"] < amount:
        raise InsufficientFunds(source_id)  # aborts the transaction, and is raised
    await accounts.update_one({"_id": {"$eq": source_id}}, {"$inc": {"balance": -amount}}, session=session)
    await accounts.update_one({"_id": {"$eq": target_id}}, {"$inc": {"balance": amount}}, session=session)
    return source["balance"] - amount


balance = await client.run_transaction(transfer)
```

Arguments other than the session come from a closure (as `amount` above) or a lambda:
`await client.run_transaction(lambda session: users.insert_one(user, session=session))`. Type
checkers see the function's result type as `run_transaction`'s.

An operation without `session=` runs outside the transaction: it does not see the transaction's
writes, and it is applied even when the transaction is aborted.

### Retries of a function

MongoDB aborts a transaction when it conflicts with another one (two transactions write the same
document) or when the primary changes, and labels the error `TransientTransactionError`: nothing
was applied, and running the transaction again is safe. `run_transaction` follows the rules of
MongoDB's drivers, for up to `timeout` (120 seconds by default) after it started:

| What happens | What `run_transaction` does |
| --- | --- |
| The function raises an error labelled `TransientTransactionError` | Aborts, waits a few milliseconds (more after each attempt), and runs the function again in a new transaction |
| The function raises anything else | Aborts and raises it |
| The commit fails with `TransientTransactionError` | Runs the function again |
| The commit's outcome is unknown (`UnknownTransactionCommitResult`: no answer, a failover, a write concern not satisfied in time) | Commits again, which applies the transaction at most once; the function does not run again |
| Still conflicting at `timeout` | Raises `TransactionConflictError` (nothing was applied; `.retryable`) |
| The commit's outcome still unknown at `timeout`, or an error after an unknown outcome | Raises `WriteOutcomeUnknownError` (the transaction may have been applied) |

The function may run more than once, so it must not have effects outside the database (send
the email after `run_transaction` returns). Once a commit's outcome was unknown, the function is
never run again, even when MongoDB then says that the transaction was aborted: a commit whose
outcome is unknown may have been applied, and running the function again could apply its writes
twice. In that case `TransactionConflictError` says so, and running the transaction again is
yours to decide.

Each retry emits a `transaction.retry` event (`retry` is `"transaction"` or `"commit"`, with
`attempt`, `error`, `code`, `code_name` and `elapsed`), logged at `INFO`.

`timeout` limits the retries, not an attempt: the client's `timeout` limits each operation.

### Options of a function

<!-- check -->
```python
await client.run_transaction(
    transfer,
    timeout=30,                                  # seconds of retries (or a timedelta)
    read_concern="majority",                     # "snapshot" (default), "majority" or "local"
    write_concern=bsonic.WriteConcern.majority(),  # the commit's (default: the client's)
    max_commit_time=5,                           # the server's time limit for each commit
)
```

* The default read concern is `"snapshot"`: every read of the transaction sees the data as of
  one point in time (majority-committed), the strongest guarantee.
* Operations in a transaction take no read preference, read concern or write concern of their
  own: the transaction's apply to all of them, a collection's give way, and a call's raise
  `ValueError` ([read preference and concerns](read-preference-and-concerns.md#in-a-transaction)).
* A transaction reads from the primary.

### Cancellation

Cancelling the task that runs a transaction (`asyncio.timeout`, `TaskGroup` cancellation)
aborts the transaction. A commit that was already sent runs to its end: it applies the
transaction or not, as it would have.

### Step by step

`run_transaction` covers most needs. To control each step, start a session and start its
transaction with `async with`: the transaction commits when the block ends, and is aborted when the
block raises, as with PyMongo's `start_transaction()` (`async with await session.start_transaction():`,
PyMongo's async form, works too):

<!-- check-setup
users = client["app"]["users"]
orders = client["app"]["orders"]
stock = client["app"]["stock"]
audit = client["app"]["audit"]
order = {"_id": bsonic.ObjectId(), "sku": "lamp"}
item = "lamp"
await stock.insert_one({"_id": item, "count": 5})
pipeline: list[dict[str, object]] = [{"$match": {}}]
batch: list[dict[str, object]] = [{"_id": bsonic.ObjectId(), "email": "b@example.com"}]
-->
<!-- check -->
```python
async with client.start_session() as session:
    async with session.start_transaction():
        await orders.insert_one(order, session=session)
        await stock.update_one({"_id": {"$eq": item}}, {"$inc": {"count": -1}}, session=session)
```

The same, with the session's methods, which is what the block does:

<!-- check-setup
order = {"_id": bsonic.ObjectId(), "sku": "lamp"}
-->
<!-- check -->
```python
async with client.start_session() as session:
    await session.start_transaction()
    try:
        await orders.insert_one(order, session=session)
        await stock.update_one({"_id": {"$eq": item}}, {"$inc": {"count": -1}}, session=session)
    except BaseException:
        await session.abort_transaction()
        raise
    await session.commit_transaction()
```

Either way you retry yourself: check `error.labels` for `"TransientTransactionError"` (run the
transaction again) and `"UnknownTransactionCommitResult"` (commit again). A block that commits or
aborts the transaction itself is left as it is when it ends. Leaving the session's
`async with` block ends the session, which aborts a transaction still in progress. A session
runs one transaction at a time.

## Sessions

`client.start_session()` returns a session; nothing is sent until its first operation. Every
operation on documents takes `session=`: inserts, updates, replaces, deletes, `find`,
`find_one`, `count_documents`, `aggregate`, the raw batch cursors, and `database.command`.
Index operations and drops do not.

<!-- check -->
```python
async with client.start_session() as session:
    await users.insert_one({"email": "ada@example.com"}, session=session)
    ada = await users.find_one({"email": "ada@example.com"}, session=session)  # sees the insert
```

Sessions are **causally consistent** by default, as with MongoDB's drivers: a read sees the
session's earlier writes and reads, whichever member of the replica set serves it. Pass
`causal_consistency=False` when the order does not matter.

### Snapshot reads

A snapshot session (`client.start_session(snapshot=True)`) reads all its data as of one point in
time: the time of its first read. It is for reports that read several collections and must see
them consistent with each other without a transaction. A snapshot session only reads (a write
raises `ValidationError`), runs no transactions, and needs a replica set or a sharded cluster
(`UnsupportedTopologyError` on a standalone server). Its reads use read concern `"snapshot"`,
whatever the client's, a database's or a collection's.

<!-- check -->
```python
async with client.start_session(snapshot=True) as session:
    orders_count = await orders.count_documents({}, session=session)
    totals = await orders.aggregate(pipeline, session=session).to_list()  # the same orders
```

### One operation at a time

A session runs one operation at a time. Await each operation, and each batch of a cursor opened
in the session, before the next one; an operation given a session that another one is using
raises `ValidationError` at once rather than waiting. (A cursor read that was cancelled, by a
timeout around it, leaves its batch on its way: the session's next operation waits for it.) Tasks that run at the same time
(`asyncio.gather`, a `TaskGroup`) each need a session of their own:

<!-- check -->
```python
async def import_user(user: dict[str, object]) -> None:
    async with client.start_session() as session:
        await users.insert_one(user, session=session)
        await audit.insert_one({"user": user["_id"]}, session=session)


async with asyncio.TaskGroup() as group:
    for user in batch:
        group.create_task(import_user(user))
```

A session is used with the client that started it; another client's raises `ValueError`.
Starting a session is cheap: MongoDB's drivers keep a pool of server sessions.

## Standalone servers

A standalone server has no transactions and no snapshot reads. bsonic raises
`UnsupportedTopologyError` (a `ConfigurationError`, not retryable) that says so, with MongoDB's
code: 20 (`IllegalOperation`) for transactions, 123 (`NotAReplicaSet`) for snapshot reads. When
the client already knows it is connected to a standalone server, the transaction is refused
when it starts; otherwise its first operation is refused by the server. Causally consistent
sessions work everywhere (a standalone server is consistent anyway). A delete that [delete
rules](modeling.md#delete-rules) apply to runs in a transaction, and is refused the same way
unless it says `atomic=False` (the rules without a transaction) or `rules=False`.

## Errors

| Error | Meaning | What to do |
| --- | --- | --- |
| `TransactionCanceledError` | A write of `client.transaction()` failed: a condition, a version, a document gone, a unique index; nothing was applied | `.errors` and `.cancellation_reasons` say which and why: decide again |
| `TransactionConflictError` | MongoDB aborted the transaction on every attempt until `timeout`; nothing was applied | Run it again later, or make transactions conflict less (smaller, fewer writes to the same documents) |
| `WriteOutcomeUnknownError` | The commit's outcome could not be found out; the transaction may have been applied | Read its writes back before running it again |
| `UnsupportedTopologyError` | A transaction or a snapshot read on a standalone server | Run a replica set |
| `ValidationError` | The session is in use by another operation, has ended, or (snapshot) was given a write; or no transaction was started | Fix the code: see the message |

See [errors and retries](errors-and-retries.md) and the [errors reference](../reference/errors.md).
