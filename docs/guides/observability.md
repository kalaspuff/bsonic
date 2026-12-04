# Observability

bsonic reports what happens as events (logged, and delivered to hooks) and keeps metrics per
operation. Neither carries document contents.

## Events

```python
client = bsonic.Client(uri, slow_operation_threshold=0.5)


@client.on("operation.slow")
def slow(event: bsonic.Event) -> None:
    print(event.message, event.fields)  # "find took 0.734 s", {"operation": "find", ...}


@client.on("server.*")
async def topology(event: bsonic.Event) -> None:  # async hooks run as tasks
    ...
```

`client.on(pattern, hook)` takes a kind or a glob and returns a function that unsubscribes the
hook; as a decorator it returns the hook. A hook that raises emits `hook.failed` and never breaks
an operation. A call's events reach hooks before the call returns; events of the connection pool
and server monitoring arrive in the background while the client is in `async with` (otherwise
with the next call). Hooks registered before the client connects see its first events too, such
as each server's discovery (`server.changed` from `Unknown`). `await client.close()` waits for the
async hooks still running.

The [events reference](../reference/events.md) lists every kind: slow operations, connection
pools cleared after errors, servers that changed their role (a new primary) or stopped
answering, and the client's own lifecycle. `close()` waits up to 5 s for the MongoDB driver to
stop; a driver that has not stopped by then (a race in the driver can deadlock its shutdown) is
reported as `client.close_timed_out`, a warning on `bsonic.client`: the client is closed, and the
driver's tasks are left behind with their connections.

## Logging

Every event is logged to the `bsonic.<category>` logger (`bsonic.operation`, `bsonic.server`,
`bsonic.pool`, ...) at its default level, with the event in `record.bsonic`. Configure it with
`LoggingConfig`:

```python
bsonic.Client(uri, logging=bsonic.LoggingConfig(levels={"server.*": "debug"}, disabled=("pool.*",)))
```

## Metrics

```python
snapshot = client.metrics()
snapshot.operations["find"].calls, snapshot.operations["find"].errors
snapshot.operations["find"].average_latency       # seconds
snapshot.operations["find"].latency_buckets       # calls per bucket of snapshot.latency_buckets_ms
snapshot.in_flight
client.reset_metrics()
```

The counters are kept in Rust without locks and read on demand. Each operation has its own:
`ping`, `server_version` (its first call; later ones answer without a request), `command`,
`list_database_names`, `drop_database`, `list_collection_names`, `insert_one`, `insert_many`,
`bulk_write` (the batch writes of models: one call each), `find_one`, `find` (the first batch of a query), `get_more` (each further batch), `update_one`,
`update_many`, `replace_one`, `delete_one`, `delete_many`, `find_one_and_update`,
`find_one_and_replace`, `find_one_and_delete`, `count_documents`, `aggregate`,
`create_indexes`, `list_indexes`, `drop_index` and `drop`, the session operations of the
core, `start_session`, `commit_transaction` and `abort_transaction`, and change streams: `watch`
(opening one) and `watch_get_more` (each batch, which waits for changes up to `max_await_time`,
so it never emits `operation.slow`). A change stream that resumes after a failover or a network
error emits `change_stream.resumed`.
