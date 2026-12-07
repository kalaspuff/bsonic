# Read preference, read concern and write concern

Three settings say how an operation meets a replica set: the **read preference** which members
serve reads, the **read concern** what data reads see, and the **write concern** how many members
acknowledge a write before it returns. Without them, MongoDB's defaults apply: reads from the
primary, read concern `"local"`, and write concern `"majority"` on replica sets.

## Where they are set

On the client, a database, a collection and a call. The narrowest one given applies, and a
collection takes its database's:

<!-- check-setup
uri = "mongodb://localhost:27017"
day = "2026-12-05"
order_id = bsonic.ObjectId()
order = {"_id": order_id, "day": day}
entry = {"event": "created"}
-->
<!-- check -->
```python
client = bsonic.Client(uri, write_concern=bsonic.WriteConcern.majority(timeout=5))

app = client.database("app", read_concern="majority")  # or client["app"].with_options(...)
audit = app.collection("audit", write_concern=bsonic.WriteConcern.majority(journal=True))
reports = app["orders"].with_options(read_preference=bsonic.ReadPreference.secondary_preferred())

await reports.find({"day": {"$eq": day}}).to_list()  # a secondary, read concern "majority"
await app["orders"].find_one({"_id": order_id}, read_preference="primary")  # this call's
await audit.insert_one(entry)  # journaled, on a majority
await app["orders"].insert_one(order, write_concern=bsonic.WriteConcern(w=1))
```

`with_options()` returns a copy; nothing is sent. `collection.read_preference`, `.read_concern` and
`.write_concern` say what applies (`None`: MongoDB's default), and so do a database's and the
client's.

| | Read preference | Read concern | Write concern |
| --- | --- | --- | --- |
| Reads: `find`, `find_one`, `count_documents`, cursors | yes, and per call | yes, and per call | |
| `aggregate` | yes, and per call | yes, and per call | for `$out` and `$merge`, and per call |
| Writes: inserts, updates, replaces, deletes | (the primary) | | yes, and per call |
| Change streams | the database's or collection's | the database's or collection's | |
| Index operations, `drop()` | (the primary) | | the database's or collection's |
| `Database.command` | the primary | in the command document | in the command document |

## Read preference

| Mode | Reads from |
| --- | --- |
| `"primary"` (default) | The primary: reads see every acknowledged write |
| `"primaryPreferred"` | The primary, or a secondary while there is none (a failover) |
| `"secondary"` | Secondaries only |
| `"secondaryPreferred"` | A secondary, or the primary when there is none |
| `"nearest"` | The member with the lowest latency, primary or secondary |

A mode's name works wherever a read preference is expected; `bsonic.ReadPreference` adds tags and
a staleness limit:

<!-- check -->
```python
nearby = bsonic.ReadPreference.nearest(tags=[{"region": "eu"}, {}], max_staleness=120)
```

- **Tags** choose among the members by the tags of the replica set's configuration: the first tag
  set that some member matches wins, and `{}` matches every member, as a last resort. Without it,
  a read that no member matches waits for one until `server_selection_timeout`, then raises
  `ServerSelectionError`.
- **`max_staleness`** (at least 90 seconds, MongoDB's minimum) leaves out the secondaries that are
  further behind the primary.

Neither goes with `"primary"`; both are checked when the read preference is built. A sharded
cluster's `mongos` passes the read preference on to the shards, and a standalone server serves
every read preference.

**A secondary may be behind the primary.** A program that reads its own writes from secondaries
does so in a causally consistent session, whose reads wait for its earlier writes (from MongoDB
8.0, a `"majority"` write is acknowledged before the secondaries apply it, so a read right after
it may not see it otherwise):

<!-- check-setup
orders = client["app"]["orders"]
order = {"_id": bsonic.ObjectId(), "day": day}
-->
<!-- check -->
```python
async with client.start_session() as session:
    await orders.insert_one(order, session=session)
    again = await reports.find_one({"_id": order["_id"]}, read_concern="majority", session=session)
```

## Read concern

| Level | Reads see |
| --- | --- |
| `"local"` (default) | The member's latest data, which a failover may roll back |
| `"available"` | As `"local"`; on a sharded cluster, possibly documents a migration left behind (orphans) |
| `"majority"` | Data a majority of the replica set acknowledged: it survives failovers |
| `"linearizable"` | Every write acknowledged by a majority before the read began; the primary only, and slower |
| `"snapshot"` | The data as of one point in time (`find`, `aggregate`; in transactions, every read) |

Sessions take only some ([read concern][read-concern]):

- A causally consistent session reads with `"local"`, `"majority"` or `"snapshot"`: bsonic
  refuses `"available"` and `"linearizable"` in it, wherever they are set, with `ValidationError`
  before anything is sent.
- A snapshot session reads with `"snapshot"`: the client's, a database's or a collection's level
  gives way to it, and a call's other level raises `ValueError`.

## Write concern

`bsonic.WriteConcern(w=..., journal=..., timeout=...)`:

- `w`: the members that acknowledge the write: a number, `"majority"`, or the name of a custom
  write concern of the replica set's configuration. `w=0` (unacknowledged writes) is refused:
  bsonic reports the outcome of every write.
- `journal=True`: acknowledged only once the write is in the on-disk journal.
- `timeout`: how long the server waits for the acknowledgments.

A write that the server applied but could not get acknowledged as asked raises
`WriteConcernError`: it stays applied (see errors and retries (`bsonic guide errors-and-retries`)).

## In a transaction

A transaction has its own read concern and write concern (`start_transaction(read_concern=...,
write_concern=...)`), and reads from the primary (transactions and
sessions (`bsonic guide transactions-and-sessions`)). Operations in it use those: a collection's settings
give way, and a call's own are refused with `ValueError`, before anything is sent, since MongoDB
would refuse or ignore them.

## Checked before anything is sent

| What | Raises |
| --- | --- |
| An unknown mode, a staleness under 90 seconds, tags or a staleness with `"primary"`, `w=0` | `ValueError` when it is built (`ConfigurationError` for a mode's name or a level given to `Client`) |
| A setting of the wrong type (`write_concern={"w": 1}`) | `TypeError` |
| An unknown read concern level | `ValueError` (`ConfigurationError` on `Client`) |
| A call's setting in a transaction, a call's read concern other than `"snapshot"` in a snapshot session | `ValueError` |
| `"available"` or `"linearizable"` in a causally consistent session | `ValidationError` |

See the configuration reference (`bsonic guide configuration#collectionwith_options`) for every
parameter, and the [example](https://github.com/kalaspuff/bsonic/blob/main/examples/read_preference_and_concerns.py).

[read-concern]: https://www.mongodb.com/docs/v8.0/reference/read-concern/
