# Examples

Every example is a runnable script with an `async def main(client=None, database=...)`. It
connects to `BSONIC_TEST_URI`, else to a server on this machine; `scripts/mongodb.py` starts one
for it:

```sh
python scripts/mongodb.py run -- uv run python examples/quickstart.py
```

The test suite runs each one against every topology, and on the in-memory MongoDB
(`tests/integration/test_examples.py`), which skips two there: `change_streams.py` (the in-memory
MongoDB has no change streams) and `observability.py` (it makes a client of its own from the
connection string). `testing.py` makes an in-memory MongoDB of its own and needs no server.

| Example | Shows |
| --- | --- |
| [quickstart.py](quickstart.py) | A unique index, inserts, queries with sort and projection, updates, duplicate keys, deletes |
| [models.py](models.py) | Models in a repository: creates, reads by id, saves of what changed with a version check, guarded and conditional updates, batches, typed queries, keyset pages |
| [pydantic_models.py](pydantic_models.py) | Pydantic models stored by bsonic (`bsonic.PydanticModel`): markers, an existing model subclassed, validators on reads, typed paths through `bsonic.attr()`, a discriminated union, JSON responses |
| [model_aggregation.py](model_aggregation.py) | Aggregations of models: a lookup, an unwind and a group with typed accumulators decoded into a result model, the elements of an array grouped, `project()` with a constant from user input, a raw stage, a cursor's batches |
| [aggregation.py](aggregation.py) | Cursors read in batches, `to_list(length)`, an aggregation pipeline, `$literal` for untrusted values |
| [repository_pattern.py](repository_pattern.py) | Repositories of your own with the queries of an aggregate under domain names, and a service whose operations (an order that takes stock, its cancellation) are transactions |
| [observability.py](observability.py) | Event hooks, logging configuration, slow operations, the client's metrics, a request's usage records (`collect()`), middleware that refuses an operation and audits writes, OpenTelemetry spans and metrics |
| [read_preference_and_concerns.py](read_preference_and_concerns.py) | Settings on a database, a collection and a call; reading your own writes from secondaries in a causally consistent session |
| [change_streams.py](change_streams.py) | A model's changes as they happen (`client.model(Order).watch()`): typed changes with the order before and after (`change_stream_images=True`), an update's fields, a resume token stored as text and resumed from; a collection's change events with `update_lookup` |
| [transactions.py](transactions.py) | Transfers between accounts: writes registered in `client.transaction()` with a check, a cancelled transaction, and a function of a session in `run_transaction` that reads models and aborts by exception |
| [testing.py](testing.py) | The in-memory MongoDB of `bsonic.testing` (no server): a unique index's refusal, faults the client retries, a lost answer, expired documents purged, `collect()` |
