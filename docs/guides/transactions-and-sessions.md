# Transactions and sessions

A **session** orders a series of operations: a read sees the session's earlier writes. A
**transaction** applies the writes of a session together, or not at all, and its reads see one
snapshot. Transactions and snapshot reads need a replica set or a sharded cluster; for
development, a single-node replica set will do (`mongod --replSet rs0`, then `rs.initiate()`, or
`python scripts/mongodb.py serve --topology replset` in a checkout of bsonic).

## Transactions

`client.run_transaction(function)` runs an async function of the session in a transaction,
commits it, and returns what the function returned. Pass the session to every operation that
belongs to the transaction:

```python
import bsonic


async def transfer(session: bsonic.Session) -> int:
    source = await accounts.find_one({"_id": source_id}, session=session)
    if source is None or source["balance"] < amount:
        raise InsufficientFunds(source_id)  # aborts the transaction, and is raised
    await accounts.update_one({"_id": source_id}, {"$inc": {"balance": -amount}}, session=session)
    await accounts.update_one({"_id": target_id}, {"$inc": {"balance": amount}}, session=session)
    return source["balance"] - amount


balance = await client.run_transaction(transfer)
```

Arguments other than the session come from a closure (as `amount` above) or a lambda:
`await client.run_transaction(lambda session: users.insert_one(user, session=session))`. Type
checkers see the function's result type as `run_transaction`'s.

An operation without `session=` runs outside the transaction: it does not see the transaction's
writes, and it is applied even when the transaction is aborted.

### Retries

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

### Options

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

`run_transaction` covers most needs. To control each step, start a session and call its
methods:

```python
async with client.start_session() as session:
    await session.start_transaction()
    try:
        await orders.insert_one(order, session=session)
        await stock.update_one({"_id": item}, {"$inc": {"count": -1}}, session=session)
    except BaseException:
        await session.abort_transaction()
        raise
    await session.commit_transaction()
```

You then retry yourself: check `error.labels` for `"TransientTransactionError"` (run the
transaction again) and `"UnknownTransactionCommitResult"` (commit again). Leaving the
`async with` block ends the session, which aborts a transaction still in progress. A session
runs one transaction at a time.

## Sessions

`client.start_session()` returns a session; nothing is sent until its first operation. Every
operation on documents takes `session=`: inserts, updates, replaces, deletes, `find`,
`find_one`, `count_documents`, `aggregate`, the raw batch cursors, and `database.command`.
Index operations and drops do not.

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

```python
async with client.start_session(snapshot=True) as session:
    orders_count = await orders.count_documents({}, session=session)
    totals = await orders.aggregate(pipeline, session=session).to_list()  # the same orders
```

### One operation at a time

A session runs one operation at a time. Await each operation, and each batch of a cursor opened
in the session, before the next one; an operation given a session that another one is using
raises `ValidationError` at once rather than waiting. Tasks that run at the same time
(`asyncio.gather`, a `TaskGroup`) each need a session of their own:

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
sessions work everywhere (a standalone server is consistent anyway).

## Errors

| Error | Meaning | What to do |
| --- | --- | --- |
| `TransactionConflictError` | MongoDB aborted the transaction on every attempt until `timeout`; nothing was applied | Run it again later, or make transactions conflict less (smaller, fewer writes to the same documents) |
| `WriteOutcomeUnknownError` | The commit's outcome could not be found out; the transaction may have been applied | Read its writes back before running it again |
| `UnsupportedTopologyError` | A transaction or a snapshot read on a standalone server | Run a replica set |
| `ValidationError` | The session is in use by another operation, has ended, or (snapshot) was given a write; or no transaction was started | Fix the code: see the message |

See [errors and retries](errors-and-retries.md) and the [errors reference](../reference/errors.md).
