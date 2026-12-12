# Change streams

A change stream reports the changes to a collection, a database or the whole deployment as they
happen: inserts, updates, replaces, deletes, drops and renames. Change streams need a replica set
or a sharded cluster; for development, a single-node replica set will do (`mongod --replSet rs0`,
then `rs.initiate()`, or `python scripts/mongodb.py serve --topology replset` in a checkout of
bsonic).

## Models

`client.model(Order).watch()` reports the changes to a model's documents as `Change[Order]`
objects, with the documents as instances of the model:

<!-- check-setup
from typing import Any

from bsonic import Attr

orders = client.collection("orders")
database = orders.database
region = "eu"
stopping = asyncio.Event()


class Checkpoints:
    async def store(self, token: object) -> None: ...

    async def load(self) -> dict[str, Any] | None: ...


class Archive:
    async def write(self, data: bytes) -> None: ...


checkpoints = Checkpoints()
archive = Archive()


async def index(order: object) -> None: ...


async def notify(order: object) -> None: ...


async def unindex(order_id: object) -> None: ...


async def ship(document: object) -> None: ...


async def cancel(order_id: object) -> None: ...


async def handle(change: object) -> None: ...
-->
<!-- check: types -->
```python
class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str]
    total: Attr[int]


async with client.model(Order).watch(full_document="when_available") as stream:
    async for change in stream:
        match change.operation_type:
            case "insert" | "replace":
                await index(change.new)  # an Order
            case "update":
                if change.update and change.update.touches(Order.status):
                    await notify(change.new)
            case "delete":
                await unindex(change.id)
        await checkpoints.store(change.resume_token.to_text())  # after the effect: at least once
```

A `Change` has:

| Attribute | What it holds |
| --- | --- |
| `operation_type` | `"insert"`, `"update"`, `"replace"` or `"delete"` (`operations=` chooses which are reported; MongoDB may report an update as a replace, so handlers of updates take replaces too) |
| `id`, `key` | The document's id, typed as the model's, and its whole key (`documentKey`: the `_id`, and the shard key's fields on a sharded collection) |
| `new` | The document after the change: what an insert or a replace wrote; for an update, what `full_document=` asks for (else `None`) |
| `old` | The document before an update, a replace or a delete, with `full_document_before_change=` (else `None`) |
| `update` | What an update changed (`None` for other operations): `updated` (the values set, by stored path, typed as the model's fields read them), `removed`, `truncated`, `touches(path)` and `get(path)` |
| `model` | The model watched; `type(change.new)` is the document's class |
| `resume_token`, `cluster_time`, `wall_time`, `namespace` | Where to resume after the change, when it was made, and its collection (`"shop.orders"`) |
| `event` | MongoDB's change event, without the documents decoded above |

`change.update.touches(Order.address)` is true when the update set the address, a field inside
it (`address.city`), or removed or truncated one; `change.update.get(Order.status)` is the value
it set there, typed (`str | None`). Instances of `change.new` and `change.old` are bound to the
repository, as those a read returns.

**Images.** `full_document="update_lookup"` reads the document as it is when the change is read
(it may hold later writes, and is `None` once the document was deleted). `"when_available"` and
`"required"` read the document as the update left it (the post-image), and
`full_document_before_change="when_available"` or `"required"` the document before the change
(the pre-image), which the collection keeps when the model declares
`change_stream_images=True` and `client.ensure_indexes(Order)` has run (with no models, it does
nothing). Asking for images of a model without it raises `ConfigurationError` before anything is
sent. With `"when_available"` a missing image is `None`; with `"required"` the server fails the
stream.

**Polymorphic models.** A base model's stream reads each document as its entity's class. A
subclass's stream reports its own entities' changes and drops the others', telling them apart by
the document's type attribute: an update tells its entity only with `full_document=` or
`full_document_before_change=`, and a delete only with `full_document_before_change=`, so a
subclass's `watch()` without them for those operations raises `ConfigurationError`. A change that
comes without any document (an image that expired, an `"update_lookup"` of a deleted document)
raises `ChangeDecodeError`, rather than being taken for another entity's.

**Several models.** `client.watch(Order, Payment)` watches several models' collections in one
stream of `Change[Order | Payment]`: one collection's stream, their database's, or the
deployment's, filtered on the server to the models' collections. `change.model` says which model
a change is of. A model and its subclass cannot be watched together: the model's stream reports
the subclass's changes already.

**Errors.** A change whose document, key or updated fields do not fit the model raises
`ChangeDecodeError` (a `DocumentDecodeError`, with `.errors` naming the fields), and the stream
goes on after it: `.resume_token` is the token after the change. Dropping or renaming the
collection raises `ChangeStreamInvalidatedError`, and the stream ends; go on with
`watch(start_after=error.resume_token)`. A stream of several collections is not invalidated by
dropping one of them.

**Large events.** A change event over 16 MiB (a large document with both images) is sent in
fragments (`$changeStreamSplitLargeEvent`, which bsonic adds to every model stream); the stream
joins them into one change, and its resume token never stops between fragments.

**Resume tokens** are `bsonic.ResumeToken`s, read-only mappings that `to_text()` turns into text
to store and `ResumeToken.from_text()` reads back. A token from outside the program (an API
client's cursor) that does not have MongoDB's shape, its text in `_data`, raises `ValueError` in
`from_text()` and before anything is sent by `watch()`. `resume_after=`, `start_after=` and
`start_at=` (a `Timestamp`, such as `change.cluster_time`) say where a stream starts, as below;
`raw_pipeline=` adds stages after bsonic's own, raw MongoDB sent as given (user input goes in
`{"$eq": value}` in a `$match` and in `{"$literal": value}` in expressions).

## Watching documents

`collection.watch()`, `database.watch()` and `client.watch()` return a `ChangeStream` of change
events as dicts. Nothing is
sent until it starts: when it is entered (`async with`), started (`await stream.start()`) or first
read. Changes made after it started are reported, so start it before the writes you want to see:

<!-- check: types -->
```python
async with orders.watch() as stream:
    async for change in stream:
        match change["operationType"]:
            case "insert":
                await ship(change["fullDocument"])
            case "delete":
                await cancel(change["documentKey"]["_id"])
```

Each change is MongoDB's [change event][change-events], as a dict: `operationType`,
`documentKey` (the `_id`, and the shard key on a sharded collection), `fullDocument` (inserts
and replaces), `updateDescription` (updates: `updatedFields`, `removedFields`,
`truncatedArrays`), `ns`, `clusterTime`, `wallTime`, and `_id`, its resume token.

`async for` waits as long as the stream is open. To do other work while nothing changes, read
with `try_next()`, which returns `None` when no change came within the server's wait
(`max_await_time`, 1 second by default):

<!-- check: types -->
```python
async with orders.watch(max_await_time=5) as stream:
    while not stopping.is_set():
        change = await stream.try_next()
        if change is not None:
            await handle(change)
```

Leaving `async with`, `await stream.close()` and garbage collection close the stream on the
server.

An event with a string that is not valid UTF-8 (a document that another writer's driver stored)
cannot be read as a dict: reading it raises `InvalidResponseError`, and the stream goes on after
it. The events around it, in the same batch too, are read, and `stream.resume_token` is past it,
so a loop that catches the error and continues loses nothing else. A model's stream raises
`ChangeDecodeError` for the same event, as for any change that does not fit its model, and
`watch_raw_batches()` hands the bytes over.

## Choosing what is reported

A pipeline after the change stream stage filters and reshapes the events: `$match`, `$project`,
`$addFields`, `$replaceRoot`, `$set`, `$unset`. It must keep `_id`, the resume token. It is sent
as given: values from user input go in `{"$eq": value}` in a `$match`, as in any filter, and in
`{"$literal": value}` in the expressions of the other stages:

<!-- check -->
```python
pipeline = [{"$match": {"operationType": "insert", "fullDocument.region": {"$eq": region}}}]
async with orders.watch(pipeline) as stream:
    ...
```

**The document of an update.** Update events carry what changed, not the document. Ask for it
with `full_document=`:

| `full_document` | `fullDocument` of an update event |
| --- | --- |
| `"default"` | none |
| `"update_lookup"` | the document as it is when the event is read (a later write may show in it; `None` when it was deleted since) |
| `"when_available"` | the document as the update left it (the post-image), or `None` when there is none |
| `"required"` | the post-image; the stream fails when it is missing |

**The document before the change.** `full_document_before_change="when_available"` or
`"required"` adds `fullDocumentBeforeChange` to update, replace and delete events (the
pre-image).

Post- and pre-images are kept only for collections that ask for them (for models, declare
`change_stream_images=True` and run `await client.ensure_indexes(Order)`, naming those models):

<!-- check-setup
await orders.insert_one({"region": region})
-->
<!-- check -->
```python
await database.command({"collMod": "orders", "changeStreamPreAndPostImages": {"enabled": True}})
```

`show_expanded_events=True` also reports the changes of collections themselves: `create` (of a
collection, a view or a time series collection, also by a first write), `createIndexes` and
`dropIndexes` (one event for each index, with its specification), `modify` (`collMod`, with
`stateBeforeChange`), and the drops of views and time series collections. Each event then carries
the collection's `collectionUUID`, and update descriptions carry `disambiguatedPaths`:

<!-- check -->
```python
async with database.watch(show_expanded_events=True, max_await_time=0.1) as stream:
    await database["audit"].create_indexes([bsonic.Index("at")])
    created, indexed = await anext(stream), await anext(stream)
    assert created["operationType"] == "create"
    assert indexed["operationDescription"]["indexes"][0]["name"] == "at_1"
```

## Resuming

`stream.resume_token` is the token to resume after the changes read so far: store it after
handling a change, and pass it to `resume_after=` when the program starts again. It moves on
while nothing changes too (the server's token of each empty batch), so a program that stores it
now and then never misses a change, and never sees one twice if it stores the token after the
change's effect:

<!-- check: types -->
```python
token = await checkpoints.load()
async with orders.watch(resume_after=token) as stream:
    async for change in stream:
        await handle(change)
        await checkpoints.store(stream.resume_token)  # after the effect: at least once
```

- `resume_after=token`: the changes after the token's.
- `start_after=token`: the same, and it also works after an invalidation (below), to go on after
  a collection was dropped and created again.
- `start_at_operation_time=timestamp`: the changes at that cluster time and after (a
  `bsonic.Timestamp`, such as a change's `clusterTime`).

A token is usable as long as the oplog still holds its change; an older one fails with a
`CommandError` of code 286 (`.code_name` `"ChangeStreamHistoryLost"`).

**Failovers and network errors** do not reach you: the stream opens again from its last token, as
MongoDB's drivers do, without losing or repeating a change, and emits a `change_stream.resumed`
event. When it cannot be opened again yet (no server within `server_selection_timeout`, a failover
that lasts longer), the read raises that error (`.retryable`), and the stream stays open: the next
read tries again from the same token. Other errors (a missing post-image with `"required"`, a
pipeline that removes `_id`) are raised, and end the stream: open a new one with
`resume_after=stream.resume_token`. Cancelling a read (`asyncio.timeout`) leaves the stream
usable and loses no change: the batch on its way goes to the next read, and the resume token
moves past its changes only as they are read.

The client's `timeout` limits each read beyond the server's wait: a read may take
`max_await_time` (1 second when it is not set) plus `timeout`.

## The end of a stream

Dropping or renaming a watched collection (or database) **invalidates** the stream: its last event
has `operationType` `"invalidate"`, and iteration then ends (`stream.alive` is `False`). A
database's or the deployment's stream reports the collection's `drop` without ending.

## Raw batches

`watch_raw_batches()` takes the same arguments and returns a `RawBatchChangeStream`, whose batches
are `RawBatch`es of BSON change events, as the server sent them, not decoded: for archiving or
forwarding changes without building Python objects. `stream.resume_token` is the token after the
last batch returned.

<!-- check: types -->
```python
async with orders.watch_raw_batches() as stream:
    async for batch in stream:
        await archive.write(bytes(batch))
        await checkpoints.store(stream.resume_token)
```

## Sharded clusters

On a sharded cluster, `mongos` reports a change once every shard has gone past its cluster time,
so that changes come in order. A shard without writes goes on with a no-op write every 10 seconds
(the server parameter `periodicNoopIntervalSecs`), so a change may come up to that much later
than on a replica set (measured: about 9.5 seconds with one shard idle). `max_await_time` does not
change this.

## Standalone servers

A standalone server has no change streams: starting one raises `UnsupportedTopologyError` (a
`ConfigurationError`, not retryable) with MongoDB's code 40573, refused before anything is sent
when the client already knows it is connected to a standalone server.

## Testing

The in-memory MongoDB of `bsonic.testing.memory_client()` answers change streams as a replica set
of its release (7.0 or 8.0) does, so tests of them need no server:

<!-- check: script -->
```python
import asyncio

from bsonic.testing import memory_client


async def main() -> None:
    client = memory_client()
    orders = client["shop"]["orders"]
    async with orders.watch(max_await_time=0.1) as stream:
        await orders.insert_one({"_id": 1, "status": "new"})
        change = await stream.try_next()
        assert change is not None
        assert change["operationType"] == "insert"
        assert change["fullDocument"] == {"_id": 1, "status": "new"}


asyncio.run(main())
```

The events, their order and cluster times, the documents and images, pipelines, resuming and the
errors are the server's, checked against 7.0 and 8.0 replica sets
([ADR 0057](../adr/0057-change-streams-in-the-in-memory-mongodb.md)). What differs:

- Resume tokens are its own: a token of a server means nothing to it, nor one of it to a server.
  A token of another store is read as a server reads another deployment's, by its cluster time: an
  event's fails with `ChangeStreamFatalError` (280) at the first event after that time, a batch's
  resumes from that time on.
- The `txnNumber` of transactions' events counts the session's transactions only, where a server's
  driver also spends a number on each retryable write; expired documents that
  `testing.purge_expired()` deletes each get a cluster time of their own, where a server's TTL
  monitor may delete a batch at one.
- It keeps what the writes changed from the first stream opened on the store on, the most recent
  64 MiB of it: an older resume point, or a cluster time from before the first stream, fails with
  `ChangeStreamHistoryLost` (286), as on a server whose oplog rolled over. `reset()` of the store
  forgets it too.
- `renameCollection` raises `UnsupportedFeatureError`: it does not run it.
- A store created with `topology="standalone"` refuses change streams as a standalone server does.

The failover tests of bsonic, and a sharded cluster's delays, need servers. In a checkout of
bsonic, `scripts/mongodb.py` starts a replica set for a command, or one to try things on:

```sh
python scripts/mongodb.py run --topology replset -- uv run pytest tests/integration
python scripts/mongodb.py serve --topology replset   # prints its URI; Ctrl-C stops it
```

See the configuration reference for every option ([`Repository.watch`](../reference/configuration.md#repositorywatch),
[`Collection.watch`](../reference/configuration.md#collectionwatch)), and the
[examples](../../examples/README.md).

[change-events]: https://www.mongodb.com/docs/v8.0/reference/change-events/
