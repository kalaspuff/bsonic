# Change streams

A change stream reports the changes to a collection, a database or the whole deployment as they
happen: inserts, updates, replaces, deletes, drops and renames. Change streams need a replica set
or a sharded cluster; for development, a single-node replica set will do (`mongod --replSet rs0`,
then `rs.initiate()`, or `python scripts/mongodb.py serve --topology replset` in a checkout of
bsonic).

## Watching

`collection.watch()`, `database.watch()` and `client.watch()` return a `ChangeStream`. Nothing is
sent until it starts: when it is entered (`async with`), started (`await stream.start()`) or first
read. Changes made after it started are reported, so start it before the writes you want to see:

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

```python
async with orders.watch(max_await_time=5) as stream:
    while not stopping.is_set():
        change = await stream.try_next()
        if change is not None:
            await handle(change)
```

Leaving `async with`, `await stream.close()` and garbage collection close the stream on the
server.

## Choosing what is reported

A pipeline after the change stream stage filters and reshapes the events: `$match`, `$project`,
`$addFields`, `$replaceRoot`, `$set`, `$unset`. It must keep `_id`, the resume token. Values from
user input go in `{"$eq": value}`, as in any filter:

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

Post- and pre-images are kept only for collections that ask for them:

```python
await database.command({"collMod": "orders", "changeStreamPreAndPostImages": {"enabled": True}})
```

`show_expanded_events=True` also reports DDL events (`create`, `createIndexes`, `modify`, ...).

## Resuming

`stream.resume_token` is the token to resume after the changes read so far: store it after
handling a change, and pass it to `resume_after=` when the program starts again. It moves on
while nothing changes too (the server's token of each empty batch), so a program that stores it
now and then never misses a change, and never sees one twice if it stores the token after the
change's effect:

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

A token is usable as long as the oplog still holds its change; an older one fails with
`ChangeStreamHistoryLost` (code 286).

**Failovers and network errors** do not reach you: the stream opens again from its last token, as
MongoDB's drivers do, without losing or repeating a change, and emits a `change_stream.resumed`
event. When it cannot be opened again yet (no server within `server_selection_timeout`, a failover
that lasts longer), the read raises that error (`.retryable`), and the stream stays open: the next
read tries again from the same token. Other errors (a missing post-image with `"required"`, a
pipeline that removes `_id`) are raised, and end the stream: open a new one with
`resume_after=stream.resume_token`. Cancelling a read (`asyncio.timeout`) leaves the stream
usable.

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

See the [configuration reference](../reference/configuration.md#collectionwatch) for every
option, and the [examples](../../examples/README.md).

[change-events]: https://www.mongodb.com/docs/v8.0/reference/change-events/
