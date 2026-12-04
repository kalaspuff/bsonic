# 0013: Read preference, read concern and write concern per level, checked before anything is sent

Status: Accepted

## Context

The client took a read preference (a mode's name) and a write concern, and transactions their
own read concern and write concern. The low-level API needs all three on a database, a
collection and a call too, with tag sets and a staleness limit on read preferences, as the design
describes for the model layer ([docs/design/api.md, section
10](../design/api.md#10-read-preference-read-concern-and-write-concern)).

Several behaviours were open: what a read preference is in Python (a mode's name, or an object
with tags and a staleness), how the settings reach the driver without a client per setting, what
a call in a transaction does with settings of its own, which settings sessions refuse, and which
operations take which settings.

The driver (`mongodb` 3.10) takes the settings on its `Database` and `Collection` handles, which
inherit the client's where they set none. In a transaction it uses the transaction's and refuses
a read concern or write concern on an operation ("Cannot set ... after starting a transaction").
MongoDB refuses `afterClusterTime`, which a causally consistent session adds to its reads, with
read concerns `"available"` and `"linearizable"` (code 72). In a snapshot session the driver
sends read concern `"snapshot"` only when the operation has no level of its own (the client's
included): with another, it sends that level, and the session reads no snapshot.

## Decision

* **`bsonic.ReadPreference` is a frozen class** with `mode`, `tags` and `max_staleness`, built with
  class methods (`ReadPreference.secondary(tags=[...], max_staleness=120)`), and checked when it
  is built: a known mode, tag sets of strings, a staleness of at least 90 seconds, neither with
  `"primary"`. A mode's name works wherever one is expected. `ReadPreferenceMode` names the modes.
* **The narrowest setting applies**: a call's, else the collection's, else the database's, else
  the client's, each of the three on its own. `database(name, ...)`, `collection(name, ...)` and
  `with_options(...)` return copies; nothing is sent. Each level says what applies
  (`collection.read_preference`).
* **One pool for every setting.** The core's `Client::with_concerns` returns a view of the client
  that shares its pool, events and metrics, and runs its operations on the backend
  `Backend::with_concerns` returns. The port is additive: its default returns none (the backend
  as it is). The driver backend returns one that shares the driver's client and builds its
  databases and collections with the settings, so that the driver merges them with the client's
  as MongoDB's drivers do.
* **In a transaction, the transaction's settings apply.** A collection's give way; a call's raise
  `ValueError` before anything is sent, since MongoDB (or the driver) would refuse or ignore
  them. A transaction reads from the primary.
* **Causally consistent sessions refuse `"available"` and `"linearizable"`**, wherever they are
  set, before anything is sent, with `ValidationError`: MongoDB refuses them once the session
  has an operation time, so a session's first read would succeed where its second fails.
* **Snapshot sessions read with `"snapshot"`**, as MongoDB's drivers make them: the level of the
  client (its connection string's too), a database or a collection gives way, as it does in a
  transaction, so that a client with read concern `"majority"` can start snapshot sessions. A
  call's other level raises `ValueError`, since it would be ignored.
* **What takes which.** Reads (`find`, `find_one`, `count_documents`, cursors) take a read
  preference and a read concern; writes take a write concern; `aggregate` takes all three (the
  write concern for `$out` and `$merge`). Change streams take their database's or collection's
  read preference and read concern, not a call's. Index operations and `drop()` take the write
  concern of their database or collection and run on the primary, as do `list_indexes()` and
  `Database.command`, whose command document holds any concern it needs.
* **`w=0` stays refused** everywhere: bsonic reports the outcome of every write.

## Consequences

* Settings on databases and collections cost nothing until used, and a view per call costs an
  allocation, not a connection.
* A misspelt mode or level, a staleness under 90 seconds and a read concern a session cannot read
  with fail at once, with a message that says what to change, instead of as a server error on
  some topologies only.
* The causally consistent session check sees only the levels bsonic was given: a
  `readConcernLevel` of `"available"` or `"linearizable"` in the connection string reaches the
  driver unchecked, and MongoDB refuses it as it would without bsonic.
* A read in a snapshot session whose level is not `"snapshot"` costs a backend handle of its own
  (an allocation).
* The model layer builds on the same levels: a model's defaults are a collection's settings, and
  its queries' settings a call's.
