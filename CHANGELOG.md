# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/) (0.x: minor versions may contain breaking changes).
Entries are generated from conventional commits with [git-cliff](https://git-cliff.org)
(`cliff.toml`) by the release workflow; edit the generated text if it needs polishing.

## [Unreleased]

## [0.7.6] - 2026-12-23

### Fixed

- **Keys chosen to be slow no longer hold up the event loop.** Where users choose the keys of
  stored documents (the labels of a dict field, the extra values of a pydantic model with
  `extra="allow"`), they could choose keys that made reads and `save()` slow: a document of 1.9 MB
  whose keys collide in the decoder's cache of key strings took over a second to read instead of
  about 10 ms, and a `save()` that replaced 40,000 top-level keys took 4 s to work out what changed.
  `bsonic.changed()`, an `update()` refused for unsaved changes, and a `save()` of many unions told
  apart by a function (or by `field(chosen_by=...)`) grew the same way with the keys that changed.
  All now take time in proportion to the document. No value was ever read under another key: the
  cache compares whole keys.

### Bug fixes

- Keys chosen to be slow no longer hold up reads and saves (#687)

### Tests

- The smoke test touches what 0.7.5 fixes (#680)

## [0.7.5] - 2026-12-15

bsonic 0.7.5 moves to mongodb 3.11, the MongoDB driver's last planned 3.x release, whose
fixes of critical bugs and security issues come as 3.11.x: its TLS does its cryptography with
aws-lc-rs where it used ring. It also brings two answers of the in-memory MongoDB in line with
servers, so that a test that passes in memory no longer fails on a server: a find of a view that
would return a document over 16 MiB, and a find's sort of more than 100 MiB without disk use, are
refused as servers refuse them. A client of MONGODB-X509 that names its user, which no
connection could authenticate, is refused at once with what to do. There is no new API.

**Upgrading from 0.7.4.** Nothing needs changing for code that works as it should; check these
(details below):

- **TLS on aws-lc-rs**: the driver's TLS (rustls) now uses AWS's libcrypto rather than ring.
  Connections, certificates and the options bsonic takes work as before, and a TLS handshake
  costs the same; each wheel is about 0.5 to 0.8 MB larger, and a build from the sdist compiles
  AWS-LC's C code.
- **The driver's handshake names an AI coding agent**: when the process runs under one whose
  environment says so (`CLAUDECODE`, `CURSOR_AGENT` and the like, or `AI_AGENT`), each connection's
  handshake carries `client.env.agent`, which servers log for each connection. The driver has no
  option to leave it out: unset those variables before connecting where it must not be sent.
- **MONGODB-X509 with a user named is a `ConfigurationError`**: a client of
  `authMechanism=MONGODB-X509` that names its user, in the connection string or as `username=`,
  fails at the startup `ping()` with a `ConfigurationError`, not retryable, where each connection
  failed with `AuthenticationError` (the driver sends the user in a field servers refuse). Leave
  the user out: the server authenticates the client as the subject of its certificate.
- **The in-memory MongoDB refuses two finds that servers refuse**: a find of a view that would
  return a document over 16 MiB and 16 KiB (`CommandError` 10334, in the batch that would hold
  it), and a find with `allow_disk_use=False` whose sort holds more than 100 MiB of the documents
  it matches, when no index gives the sort's order (292). The in-memory MongoDB answered both
  before: a find that sorts that much needs `allow_disk_use` left unset or `True`, as it does on a
  server. Servers are unchanged.

### Dependencies

- **The MongoDB driver is mongodb 3.11** (it was 3.10.2): the driver's last planned 3.x release,
  whose fixes of critical bugs and security issues come as 3.11.x. Its TLS (rustls) now does its
  cryptography with aws-lc-rs, AWS's libcrypto, where it used ring: bsonic's TLS works as before
  (the smoke test of every wheel now completes a TLS handshake with it), each wheel is about 0.6
  MB larger, and building from the sdist compiles AWS-LC's C code too, as it compiled ring's. The
  driver's handshake with each server now also names the AI coding agent the process runs
  under, when its environment says so, as `client.env.agent` in the metadata that servers log for
  each connection: `claude_code` for `CLAUDECODE`, `cursor` for `CURSOR_AGENT` and the like, or
  the value of `AI_AGENT` (lowercased, at most 64 characters). The driver has no option to leave
  it out: an application that must not send it unsets those variables before it connects ([#670](https://github.com/kalaspuff/bsonic/pull/670)).

### Bug fixes

- **MONGODB-X509 with a user named is refused with what to do**: a client of
  `authMechanism=MONGODB-X509` that named its user, in the connection string or as `username=`,
  failed each connection with `AuthenticationError: ... Authentication failed`, even for the
  certificate's own subject, because the MongoDB driver (mongodb 3.10 and 3.11) sends the user to
  the server's `authenticate` as `username`, a field the server refuses (it takes `user`). Such a
  client now fails at first use with a `ConfigurationError` that says to leave the user out: the
  server then authenticates it as the subject of its certificate. The user is refused rather than
  dropped, so that a client naming one user never authenticates as another ([#681](https://github.com/kalaspuff/bsonic/pull/681), [#672](https://github.com/kalaspuff/bsonic/issues/672)).

### The in-memory MongoDB

- **A find of a view refuses a document over 16 MiB as servers do**: a server runs a find of a
  view as an aggregation of the view's source, and refuses a document it would return that takes
  more than 16 MiB and 16 KiB (10334, "PlanExecutor error during aggregation :: caused by ::
  BSONObj size: ..."), in the batch that would hold it (a later one fails its `getMore`); the
  in-memory MongoDB returned it, so a test of such a view passed in memory and failed on a server.
  It now refuses it the same way, as it already did for an `aggregate()` of the view; checked
  against MongoDB 7.0 and 8.0 (9.0 refuses at the same points with the same code, worded
  "Serializing Document failed") ([#676](https://github.com/kalaspuff/bsonic/pull/676), [#666](https://github.com/kalaspuff/bsonic/issues/666)).
- **A find's sort past 100 MiB without disk use is refused as servers refuse it**: a find with
  `allow_disk_use=False` sorted any number of documents, where a server refuses a sort in memory
  that holds more than 100 MiB (292, "Sort exceeded memory limit of 104857600 bytes, but did not
  opt in to external sorting."), so a test passed in memory that failed on a server. It is now
  refused the same way when no index gives the sort's order: past 100 MiB of the documents the
  filter matches, or with a limit of those it keeps (with the server's added "Aborting operation.
  Pass allowDiskUse:true to opt in."), counting documents as projected when the server projects
  them before it sorts. Checked against MongoDB 7.0 and 8.0 (9.0 by hand). It counts documents as
  their BSON, a little less than a server does, so a sort just under the limit may be refused by
  a server only. Only a find without disk use looks for an index that gives its order, so other
  finds take no longer than in 0.7.4 ([#677](https://github.com/kalaspuff/bsonic/pull/677), [#683](https://github.com/kalaspuff/bsonic/pull/683), [#660](https://github.com/kalaspuff/bsonic/issues/660)).
## [0.7.4] - 2026-12-15

bsonic 0.7.4 is a release of fixes, most of them found by running bsonic for the first time
against deployments that need users and take only TLS, as production deployments do (CI now runs
the whole integration suite on such a replica set). Credentials given as keywords take the
connection string's `authSource` and `authMechanism`, a refused authentication says what to check,
and TLS options and files that bsonic cannot use are refused by name with a `ConfigurationError`
rather than a retried `NetworkError`. Closing a cursor while its next batch comes gives its
connection back, the in-memory MongoDB refuses a command that would hold too much with an error
rather than abort the test process, and reads its indexes in a `$lookup`, which makes a
`join()` of 100 documents there 19 times faster. A few hot paths are faster too. There is no new API.

**Upgrading from 0.7.3.** Nothing needs changing for code that works as it should; check these
(details below):

- **Credentials given as keywords take the connection string's `authSource`**: with
  `Client("mongodb://db.internal/?authSource=app", username=..., password=...)` the user is looked
  up in `app`, where 0.7.3 looked it up in `admin`. A client whose user is in `admin` and whose
  string names another `authSource` now fails with `AuthenticationError`: take `authSource` out of
  the string, or pass `auth_source="admin"`. A string without `authSource` still looks a keyword
  user up in `admin`, and `auth_source=` still overrides the string. A string's `authMechanism`
  (with `authMechanismProperties`) now applies to keyword users too, where SCRAM and PLAIN were
  refused with `ConfigurationError` ("No username provided").
- **A TLS file that cannot be read is a `ConfigurationError` that names it**, raised by the
  startup `ping()` and not retryable: a missing or unreadable `tlsCertificateKeyFile`, or a
  directory in its place, raised a retryable `NetworkError` ("No such file or directory"), which
  retry loops retried; a `tlsCAFile` that is a directory refused every server, a
  `ServerSelectionError` after `server_selection_timeout`. A missing `tlsCAFile` was a
  `ConfigurationError` already.
- **Messages**: a refused authentication's `AuthenticationError` says what to check (the user
  name, its password and the database that holds the user; `authMechanism=SCRAM-SHA-1` for a user
  of SCRAM-SHA-1 alone on MongoDB 9.0; the subject of a client certificate for `$external`), and
  `tlsAllowInvalidHostnames` and `tlsDisableOCSPEndpointCheck`, refused as before with a
  `ConfigurationError`, are named in it rather than reported as "Unsupported option at offset N".
  Tests that match on message text need to follow.
- **The in-memory MongoDB refuses what servers refuse, and what would exhaust memory**: a
  document of an aggregation's results over 16 MiB and 16 KiB (`CommandError` 10334), a `$sort`
  or `$group` over 100 MiB with `allow_disk_use=False` (292), a `$push` or `$addToSet` over 100 MiB (146) and
  `$lookup` matches of one document over 100 MiB (4568, or 146 as 8.0's slot-based engine
  answers), which it used to answer; and one command that holds more than 1 GiB of documents at
  once, or a document over 512 MiB between two stages, is `UnsupportedFeatureError`, where it
  answered or aborted the process. A test that needs such a command answered needs a server, as
  production does. Servers are unchanged.

### Connecting to production deployments

- **Credentials given as keywords take the connection string's `authSource`**:
  `Client("mongodb://db.internal/?authSource=app", username=..., password=...)` looked the user
  up in `admin`, since the driver keeps a string's `authSource` only when the string holds a user,
  and failed with `AuthenticationError` for a user of `app`. `auth_source=` still overrides it; a
  string without `authSource` still looks a keyword user up in `admin`, as the deployment guide
  says; the docstring of `auth_source` and the configuration reference, which said the string's
  database, say which holds for which user ([#653](https://github.com/kalaspuff/bsonic/pull/653)).
- **Credentials given as keywords take the connection string's `authMechanism`**:
  `Client("mongodb://db.internal/?authMechanism=SCRAM-SHA-1&authSource=app", username=...,
  password=...)` failed with `ConfigurationError: ... No username provided for SCRAM
  authentication`, since the driver checks a string's mechanism while it parses the string,
  before the keyword user is there, which left keyword users no way to name a mechanism (the hint
  above for a user of SCRAM-SHA-1 alone on MongoDB 9.0 failed for them). A keyword user now
  takes the string's `authMechanism` and `authMechanismProperties`, with the string's
  `authSource` or else `admin` for SCRAM (`$external` for PLAIN); a string with a user of its
  own is read as before ([#671](https://github.com/kalaspuff/bsonic/pull/671), [#668](https://github.com/kalaspuff/bsonic/issues/668)).
- **A refused authentication says what to check**: on MongoDB 9.0, a user of a database other
  than `admin` whose credentials are SCRAM-SHA-1 alone failed with "Unable to use SCRAM-SHA-256
  based authentication for user without any SCRAM-SHA-256 credentials registered", although the
  deployment guide said the mechanism is negotiated: the driver asks the server for the mechanisms
  of the user of that name in `admin`, whatever database holds the user, which 9.0 answers with
  both SCRAM mechanisms for a name it does not know (7.0 and 8.0 with none, and the driver then
  takes SCRAM-SHA-1), and the driver picks SCRAM-SHA-256. The `AuthenticationError` now says to
  set `authMechanism=SCRAM-SHA-1` (or give the user SCRAM-SHA-256 credentials), and the guide says
  where negotiation holds. Wrong credentials say to check the user
  name, its password and the database that holds the user, and a refused client certificate that
  a user of `$external` must be named as its subject ([#655](https://github.com/kalaspuff/bsonic/pull/655), [#654](https://github.com/kalaspuff/bsonic/issues/654)).
- **`tlsAllowInvalidHostnames` is refused by name**, as the deployment guide says: the connection
  string failed at the startup `ping()` with the driver's "Unsupported option at offset N ... An
  option with a similar name exists: tlsallowinvalidcertificates", which pointed at the option that
  turns off every check of the server's certificate. bsonic's TLS (rustls) always checks that the
  certificate names the host; the `ConfigurationError` now says to give the server such a
  certificate, or `tlsInsecure=true` for a test deployment only. `tlsDisableOCSPEndpointCheck`,
  which failed as an "Unsupported option at offset N" without its name, is refused by name too
  (bsonic's TLS contacts no OCSP endpoint: leave it out) ([#649](https://github.com/kalaspuff/bsonic/pull/649)).
- **A `tlsCertificateKeyFile` that cannot be read is a `ConfigurationError` that names it**: a
  missing or unreadable client certificate raised `NetworkError: network error: No such file or
  directory (os error 2)`, which names no file and says to retry (`retryable` is true for network
  errors), as an application's retry loop then did for nothing; a directory in its place (what a
  bind mount of a missing file makes) did the same. A `tlsCAFile` that is a directory, which the
  driver read as an authority of no certificates, so that every server was refused as
  `ServerSelectionError`, is refused by name too ([#651](https://github.com/kalaspuff/bsonic/pull/651)).

### Bug fixes

- **Closing a cursor while its next batch comes gives its connection back**: `close()` (or
  leaving `async with`, or a `pages()` loop with `prefetch()` that ends early) cancels the batch
  on its way, and the core then left the driver's cursor, with its unfinished `getMore`, in place
  for that batch to close when it arrived, which a cancelled batch never does. The cursor stayed
  open on the server and its connection checked out for as long as anything referenced the
  cursor, and the client's `close()` then waited its whole 5 s for the driver to stop and gave up
  (`client.close_timed_out`), leaving the driver's tasks and connections behind. The cursor is now
  closed as soon as the cancelled batch ends; change streams take the same path ([#661](https://github.com/kalaspuff/bsonic/pull/661)).

### The in-memory MongoDB

- **The in-memory MongoDB refuses a command that would hold too much, rather than end the
  process**: a pipeline whose results, `$sort`, `$group` or `$lookup` matches took more memory than
  the test process had made it abort ("memory allocation failed"), taking the whole test run down.
  One command now holds at most 1 GiB of documents at once (its results, what a `$sort` sorts, the
  groups of a `$group`) and a document between two stages at most 512 MiB, and refuses past that
  with `UnsupportedFeatureError`, whose message says what was too large and how to read less,
  never what the documents hold. Where a server refuses earlier, it refuses as the server does:
  results over 16 MiB and 16 KiB (10334), a `$sort` or `$group` over 100 MiB with
  `allow_disk_use=False` (292), a `$push` or `$addToSet` over 100 MiB (146), and `$lookup` matches
  over 100 MiB (4568, or 146 in 8.0's slot-based engine), checked against MongoDB 7.0 and 8.0.
  Results of an aggregation of stored documents are copied as their BSON, which made an
  aggregation of 10,000 documents about twice as fast, while `$lookup`, and with it `join()` and
  the fetches of `first()`, loses none of the speed it had in 0.7.3 ([#659](https://github.com/kalaspuff/bsonic/pull/659), [#664](https://github.com/kalaspuff/bsonic/pull/664), [#581](https://github.com/kalaspuff/bsonic/issues/581)).

### Performance

- **`$lookup` on the in-memory MongoDB reads the documents an index finds**: it read every
  document of the other collection for each document it joined, even by `_id`, so `join()`, the
  fetches of `first()` and a test suite's lookups grew with the product of the two collections.
  An equality join now reads through the index of `_id`, or one whose first key is `foreignField`,
  as finds do, when one finds the values exactly (no null, array or regular expression), and
  returns the same documents in the same order (the collection's). Of 2,000 houses with 2,000
  owners, a `join()` of 100 houses takes 0.71 ms of CPU rather than 13.5 ms, and one whose
  condition on the owner makes the `$lookup` run for every house 5.0 ms rather than 262 ms; a
  `$lookup` that no index serves is as fast as before (measured with `--profile dist` wheels on
  Python 3.15) ([#675](https://github.com/kalaspuff/bsonic/pull/675), [#667](https://github.com/kalaspuff/bsonic/issues/667)).
- **A `bsonic.PydanticModel`'s constructor and `model_validate()` check their input for less**:
  the check that refuses `_id`, the fields bsonic sets and `None` where a codec's type takes none
  reads the class's own attributes once rather than twice, 385 to 315 ns per call (timed in one
  process, Python 3.13), about half of what the constructor gained between 0.6.0 and 0.7.3 (2.6
  to 2.75 µs) ([#650](https://github.com/kalaspuff/bsonic/pull/650)).
- **Updates and filters ask whether a path names elements in a loop**: a path's check for
  `each()` and `where()` segments, which each update and each condition a filter compiles runs,
  used `any()` of a generator: building and compiling a `find()` of four conditions takes 478 ns
  less (9.0 to 8.5 µs), and an update by id about 0.1 to 0.2 µs less (timed in one process,
  Python 3.13) ([#652](https://github.com/kalaspuff/bsonic/pull/652)).
- **The in-memory MongoDB inserts nearly as fast as in 0.7.0 again**: the check of 0.7.2 that refuses
  an inserted document with an element more than 180 levels deep walked every document; it now
  skips those too short to nest that deep (under 1,267 bytes), as the check of 200 levels beside
  it does. An `insert_many()` of 1,000 documents of 10 fields took 3.36 ms of CPU in 0.7.3 against
  2.65 ms in 0.7.0, and takes 2.84 ms; a `batch_create()` of 1,000 models 7.60 ms, now 7.09 ms
  (6.82 ms in 0.7.0) ([#656](https://github.com/kalaspuff/bsonic/pull/656)).

### Documentation

- **The performance tables are measured again** on the code of 0.7.4: the README's,
  `docs/guides/performance.md`'s and `docs/guides/pydantic.md`'s. Every CPU figure is within 3% of
  the one it replaces, and the ratios the guides state still hold; "change a field, save" of a
  model validated on reads costs 115 µs where it cost 106, about 5 µs of which come from 0.7.0's
  save of what a validated read's validators changed, which the guide now says
  ([#658](https://github.com/kalaspuff/bsonic/pull/658)).

## [0.7.3] - 2026-12-13

bsonic 0.7.3 is a release of fixes, from two trials of 0.7.2 (a web backend on a replica set, with
FastAPI and Strawberry's GraphQL, and the port of an application from another ODM) and from
bringing the in-memory MongoDB closer to servers. A batch or a transaction refuses a document too
large before sending it, every `ValidationError` says what is wrong in `.errors`, `bsonic.or_()`
of no conditions matches nothing, required references are non-null in GraphQL schemas, the
classes of `bsonic.strawberry` are types to every type checker, the pytest plugin no longer grows
a replica set by gigabytes, and the in-memory MongoDB refuses what it used to answer wrongly or
crash on. The only new API is `bsonic.strawberry.from_pydantic()` and `to_pydantic()`, typed
helpers that give pyright users back what the fix of the classes' types took from them.

**Upgrading from 0.7.2.** Nothing needs changing for code that works as it should; check these
(details below):

- **`bsonic.or_()` of no conditions matches no document**, where it raised `ValueError`: `a |
  or_()` is `a`, and `a & or_()` matches nothing. `bsonic.and_()` of no conditions is still
  refused.
- **A document over 16 MiB is refused on its own, before anything is sent**: a batch reports it
  alone in `BatchWriteError.failed` and sends its other writes (`batch_create()` creates the
  others, where it raised `DocumentTooLargeError` and created none); in a transaction it is a
  `TransactionCanceledError` with the `DocumentTooLargeError` in `.errors`, on servers as on the
  in-memory MongoDB (servers raised a bare `DocumentTooLargeError`), so a handler that answers 413
  looks there; `update()` and `find_one_and_update()` refuse an update document over 16 MiB.
- **`ValidationError.errors` lists the problem** of the errors where it was empty
  (`InvalidDocumentError`, `DocumentTooLargeError`, a refused argument): one `FieldError` at its
  path within the document, or at `"__model__"`. A handler that answers with `.errors` answers
  one entry where it answered `[]`. Errors that set their own field errors, `DocumentDecodeError`
  among them, are as before.
- **GraphQL schemas of `bsonic.strawberry`'s `refs=`**: a required reference (`Ref[Author]`) is
  non-null, `author: AuthorType!`, where it was nullable, which clients generated from the schema
  see; `Ref[Author] | None` stays `AuthorType`. A required reference whose document was deleted
  fails its field with `DocumentNotFoundError`, where 0.7.2 answered `author: null`, and GraphQL
  nulls the nearest nullable field above it, as for any non-null field: for a post in a `posts:
  [PostType!]!` list, the whole `posts` field (or further up, when that is non-null too).
- **What type checkers see of `bsonic.strawberry.type()` and `input()`**: pyright, mypy, pyrefly
  and ty all see the class you wrote, with a keyword-only `__init__` of the fields it declares (a
  declared field whose model gives it a default stays required to them, and an `all_fields=True`
  class takes no arguments). pyright no longer sees the `from_pydantic()` and `to_pydantic()` that
  the decorator adds: call `bsonic.strawberry.from_pydantic(AuthorType, author)` and
  `bsonic.strawberry.to_pydantic(given, Author)`, new in 0.7.3 and typed for every checker, or mark
  the calls `# type: ignore[attr-defined]`.
- **Messages and API errors**: an invalid `bsonic.ObjectId` path or query parameter gives FastAPI
  one 422 error at the parameter, `"type": "object_id"`, where it gave two at pydantic's
  internals. Messages say "an Order" and "on its only attempt"; the `ServerSelectionError` of a
  cursor whose server is gone says that a cursor reads its next batch only from the server that
  opened it; and the refusal of a typed condition in a raw collection call says what to write
  instead. Tests that match on message text need to follow.
- **The pytest plugin on a server, with `bsonic_index_modules`**: the tests of a worker share one
  database, `bsonic_test_<worker>_...`, whose indexes are made once and which is put back as new
  after each test, rather than a database named for each test; and the fixture's `createIndexes`
  commands come from a client of the plugin's own, which a test's telemetry and middleware no
  longer see. Without `bsonic_index_modules`, with a `default_database`, or on the in-memory
  MongoDB, nothing changes.
- **The in-memory MongoDB refuses more, and answers with servers' codes**: a command that brings a
  string or a field name that is not valid UTF-8 is refused whole (`UnsupportedFeatureError`; an
  `insert_many()` or a batch with one such document inserts none), so a test of how an
  application reads such stored documents needs a server; a pipeline that keeps more than 256 MiB
  for one document, or an `$unwind` that makes more than 256 MiB of copies of one, is
  `UnsupportedFeatureError` (an array of small values that `$concatArrays` doubles reaches this
  before its own 64 MiB limit); `create` with an option no server knows fails with 40415, an
  unknown stage after one it does not run with 40324, `$out` and `$merge` of a value that is
  neither a name nor a document with 16990 and 14, `getParameter` outside `admin` with 13, and a
  collectionless `$listCatalog` there with 73. Servers are unchanged.

### Bug fixes

- **A document too large is refused before a batch or a transaction sends it**: bsonic refused an
  insert or a replacement over 16 MiB before sending it only in single writes and `insert_many()`.
  In a batch on MongoDB 8.0 and later, a write over 16 MiB and 16 KiB made the server refuse the
  whole `bulkWrite` request, and bsonic reported every write of the batch as
  `WriteOutcomeUnknownError` although none was applied, leaving each instance with a write to
  settle; a transaction raised a bare `DocumentTooLargeError` on a server and
  `TransactionCanceledError` on the in-memory MongoDB. bsonic now refuses each insert, replacement
  and update whose document is over 16 MiB before anything is sent, on every write path and
  backend: a batch reports it alone in `BatchWriteError.failed` and sends its other writes
  (`batch_create()` included, which used to raise `DocumentTooLargeError` and create none), and a
  transaction raises `TransactionCanceledError` with it in `.errors`. `update()` and
  `find_one_and_update()` refuse an update document over 16 MiB the same way ([#606](https://github.com/kalaspuff/bsonic/pull/606), [#601](https://github.com/kalaspuff/bsonic/issues/601)).
- **Every `ValidationError` lists its problem in `.errors`**: an `InvalidDocumentError` (a `dict`
  key that starts with `$` or holds `.`, documents nested too deep, an integer over 64 bits), a
  `DocumentTooLargeError` and the refusals of arguments had an empty `.errors`, so a handler that
  answers with it (the web applications guide's 422 handler) answered `{"detail": []}`. Such an
  error now lists the one problem it names as a `FieldError`: at its path within the document
  (`metadata`, `metadata[…]`, without the model's name), or at `"__model__"` when it is the whole
  document's or request's; values stay out, as in the messages. The web applications guide answers
  a `DocumentTooLargeError` with a 413 ([#607](https://github.com/kalaspuff/bsonic/pull/607), [#600](https://github.com/kalaspuff/bsonic/issues/600)).
- **`bsonic.or_()` of no conditions matches no document**: it raised `ValueError`, so a filter
  layer that builds alternatives from a list that may be empty
  (`or_(*(Order.customer == c for c in visible))`) had to check for the empty list first, and had
  no way to say "match nothing" (the guides now give this one, sent as `{"_id": {"$in": []}}`). It
  goes away when combined (`a | or_()` is `a`, `a & or_()` matches nothing), and works wherever a
  condition goes: queries, `elem_match()`, `pull()`, `where()`'s array filters and `expr.cond()`.
  `bsonic.and_()` of no conditions and the bools `True` and `False` stay refused, since they would
  match every document (or none) by mistake more often than on purpose; their messages now say to
  use `or_()` to match nothing and `find()` without a condition to match everything ([#628](https://github.com/kalaspuff/bsonic/pull/628), [#641](https://github.com/kalaspuff/bsonic/pull/641), [#620](https://github.com/kalaspuff/bsonic/issues/620)).
- **`pull()` of a negated condition on an array of values is taken by servers**: `Item.tags.pull(lambda
  tag: ~(tag == "x"))` was sent as `{"$pull": {"tags": {"$not": {"$eq": "x"}}}}`, which servers (and
  the in-memory MongoDB) refuse with "unknown top level operator: $not": they read a `$pull`
  condition that starts with `$not` as a query on the fields of document elements. Another of the
  condition's operators now goes first, or `$nin` of no values (which every element passes) when
  `$not` is its only one, so the same elements are removed ([#645](https://github.com/kalaspuff/bsonic/pull/645), [#639](https://github.com/kalaspuff/bsonic/issues/639)).
- **A required reference of `bsonic.strawberry`'s `refs=` is non-null in the GraphQL schema**:
  `refs=` made every reference field nullable, so a required `Ref[Author]` became `author:
  AuthorType` and a port's public schema changed for every required reference. The field now
  follows the model's annotation: a required reference is `AuthorType!`, and `Ref[Author] | None`
  stays `AuthorType`. When the document of a required reference is gone, the field fails with a
  `DocumentNotFoundError` that names the model (and the id when it is an `ObjectId`; another id stays
  in `.id`, out of what the client sees), and GraphQL nulls the nearest nullable
  field above it; an optional reference resolves to `null` then, as before
  ([#623](https://github.com/kalaspuff/bsonic/pull/623), [#615](https://github.com/kalaspuff/bsonic/issues/615)).
- **Papercuts of a web backend**: an invalid `bsonic.ObjectId` path or query parameter (which
  FastAPI validates in pydantic's Python mode) gave two 422 errors, one for each choice of its
  schema, at locations that named pydantic's internals; it is now one error at the parameter's
  location (`"type": "object_id"`, "Input should be an ObjectId: 24 hexadecimal digits"). Messages
  put "an" before a name that takes it ("create() of an Order", "an int") rather than "a Order". A
  transaction that conflicted on its only attempt says "on its only attempt" rather than "on each of
  1 attempts". A client used in a parent process says in the child that it "was used before
  fork()", and the deployment guide says that a client the parent created and never used is not
  refused. The guides' FastAPI lifespans are annotated `AsyncGenerator[None]` (pyright's strict
  mode refuses `AsyncIterator` with `@asynccontextmanager`), and their codec recipes mark their
  methods `@override` ([#609](https://github.com/kalaspuff/bsonic/pull/609), [#604](https://github.com/kalaspuff/bsonic/issues/604)).
- **A cursor whose server is gone is no longer said to need a primary**: when the member that
  opened a cursor went down and monitoring marked it unreachable before the next `getMore`, the
  read waited out `server_selection_timeout` and raised `ServerSelectionError` saying that none of
  the members that answered, the new primary among them, suited the operation because "a read of
  the primary needs a primary". It now says that a cursor reads its next batch only from the
  server that opened it, and to read again from the start ([#599](https://github.com/kalaspuff/bsonic/pull/599)).
- **A raw collection call given a typed condition says what to write instead**: a `bsonic.Condition`
  passed where a raw `client.collection(...)` call takes a filter (`count_documents()`, `find()`,
  `update_one()`, an aggregation stage or `$match`) was refused as "must be a dict (or another
  mapping), got _And", naming a class of bsonic's own. The refusal now says that it is a bsonic
  condition, that a raw call takes its MongoDB filter (`condition.to_filter()`), and how to read and
  write through the model instead (`Model.find(client, condition)` and `.count()`, `.ids()`,
  `.distinct(path)`, `.update(...)`, `.delete()`). An update action given as a raw update, and a
  sort key or a path given as a raw sort, say the same of themselves
  ([#632](https://github.com/kalaspuff/bsonic/pull/632), [#626](https://github.com/kalaspuff/bsonic/issues/626)).
- **The refusal of a union whose documents look alike names a field that could choose its member**:
  a field whose value is a union of embedded documents stored alike (`payload: PayloadV1 |
  PayloadV2`) was refused with the discriminator and the codec as the ways out, which add a field
  to each stored document or duplicate what a sibling field already says. The refusal now also
  gives the way of a field declared before the union that says which member it is (a schema
  version): `Annotated[PayloadV1 | PayloadV2, bsonic.ChosenBy("schema_version", {1: PayloadV1, 2:
  PayloadV2})]` on a pydantic model, `field(chosen_by=...)` on a native one, naming the model's
  own `int`, `str`, `Literal` and enum fields declared before it, which could
  ([#633](https://github.com/kalaspuff/bsonic/pull/633), [#627](https://github.com/kalaspuff/bsonic/issues/627)).

### Typing

- **Classes made by `bsonic.strawberry.type()` and `input()` work as types under every type
  checker**: the decorators were annotated as returning Strawberry's
  `type[StrawberryTypeFromPydantic[M]]`, so ty 1.x refused every annotation that named a decorated
  class (`-> AuthorType | None` in a resolver: `invalid-type-form`), and pyright read the name as
  Strawberry's protocol, without the class's own fields. They now return the class they are given,
  which pyright, mypy, pyrefly and ty all see as the class you wrote, with a keyword-only
  `__init__` of the fields it declares (`dataclass_transform`, as `strawberry.type` has; mypy and
  pyrefly took no arguments before, and a declared field whose model gives it a default stays
  required to them). No checker sees the `from_pydantic()` and `to_pydantic()` methods that the
  decorator adds when the class is created, which pyright accepted in 0.7.2, so two functions call
  them with types that pyright, mypy (with pydantic's plugin too), pyrefly and ty see:
  `bsonic.strawberry.from_pydantic(AuthorType, author)` gives an `AuthorType`, and
  `bsonic.strawberry.to_pydantic(given, Author)` an `Author` (the model the class was made for, or
  a base class of it); a class that no decorator of `bsonic.strawberry` made is refused with a
  `TypeError`. The guides call them without ignore marks. The methods are unchanged, and a call of
  one needs `# type: ignore[attr-defined]` (`# ty: ignore[missing-attribute]` for ty) under a
  checker ([#610](https://github.com/kalaspuff/bsonic/pull/610), [#643](https://github.com/kalaspuff/bsonic/pull/643), [#603](https://github.com/kalaspuff/bsonic/issues/603), [#637](https://github.com/kalaspuff/bsonic/issues/637)).
- **pydantic's mypy plugin types a `PydanticModel` that extends a plain pydantic model**: with
  `plugins = pydantic.mypy`, mypy refused the fields a stored model inherits from a plain
  `pydantic.BaseModel` base (`class StoredEvent(Event, bsonic.PydanticModel)`) in its constructor
  and `create()` ("Unexpected keyword argument"), since the plugin turns off the
  `dataclass_transform` of pydantic's metaclass only, not of the one bsonic derives from it. Type
  checkers now see pydantic's metaclass; nothing changes at runtime
  ([#644](https://github.com/kalaspuff/bsonic/pull/644), [#638](https://github.com/kalaspuff/bsonic/issues/638)).
- **bsonic is checked with ty** (Astral's type checker, 1.4) beside pyright, mypy and pyrefly: the
  typing suite and the examples (`scripts/check_typing.py`: each `assert_type` holds and refusals
  fall on exactly the marked lines) and the guides' code (`scripts/check_guides.py`), in CI. Where
  ty reads code differently from the others, the suite records it: ty keeps literal types in an
  inferred type variable (`expr.cond(..., then="bulk", otherwise="single")` is an
  `Expression[Literal["bulk", "single"]]`, still an `Expression[str]` where one is wanted), does not
  refuse a keyword that a `**kwargs: Unpack[TypedDict]` leaves undeclared
  (`client.watch(Order, pipeline=[])`), and, as pyright does, checks a model's class keywords ([#613](https://github.com/kalaspuff/bsonic/pull/613)).

### Testing and the in-memory MongoDB

- **The pytest plugin no longer grows a replica set by gigabytes**: on a server, `bsonic_client`
  made a new database for every test, ensured the indexes of every model of `bsonic_index_modules`
  there and dropped it after the test, which took about half a second a test for 40 models and
  made each member of a replica set grow past 2 GiB within a hundred tests. With
  `bsonic_index_modules`, each worker now has a database of its own whose collections and indexes
  are made once, and which is put back after each test: emptied, with the collections the test made
  dropped and those it dropped or changed made again, so each test still finds it as new (about
  4 ms a test; 1,000 tests kept each member under 300 MiB). The database is named
  `bsonic_test_<worker>_...` rather than for the test, and dropped as the run ends. The testing
  guide says what a run costs a replica set, and how `minSnapshotHistoryWindowInSeconds=0` helps
  ([#640](https://github.com/kalaspuff/bsonic/pull/640), [#635](https://github.com/kalaspuff/bsonic/issues/635)).
- **The in-memory MongoDB refuses strings and field names that are not valid UTF-8**: a document
  built from bytes (`bsonic.RawDocument`) whose strings or field names are not valid UTF-8 was
  stored, and the query engine then read such an element as missing, where a server reads it as a
  string of its bytes: `{"s": {"$exists": True}}` counted 0 where a server counts 1, and
  `$objectToArray` left the field out. The in-memory MongoDB now refuses a command that brings
  such a string or name (a document to insert, a replacement, an update, a filter, a pipeline)
  with `UnsupportedFeatureError` naming where it is, before it runs; servers are unchanged ([#621](https://github.com/kalaspuff/bsonic/pull/621), [#582](https://github.com/kalaspuff/bsonic/issues/582)).
- **The in-memory MongoDB answers more commands with servers' codes**: `create` with an option
  no server knows (`{"create": "c", "bogus": 1}`) is refused with 40415 (`IDLUnknownField`), as
  servers refuse it before anything else, rather than as an unsupported option (options servers
  have and the in-memory MongoDB does not, such as `capped`, stay `UnsupportedFeatureError`). An
  aggregation checks the name of every stage before it refuses one it does not run, so
  `[{"$out": "o"}, {"$nope": {}}]` fails with 40324 as on a server, and `$out` and `$merge` of a
  value that is neither a name nor a document fail with the server's 16990 and 14.
  `getParameter` on a database other than `admin` is refused with 13 (in a transaction on MongoDB
  8.0, 263, as before), and a collectionless `$listCatalog` there with 73, which aborts a
  transaction, rather than 263; each refusal that a server makes as it parses a command leaves the transaction as a server does
  (a first command never starts it, a later one leaves it running)
  ([#622](https://github.com/kalaspuff/bsonic/pull/622), [#583](https://github.com/kalaspuff/bsonic/issues/583), [#588](https://github.com/kalaspuff/bsonic/issues/588)).
- **The in-memory MongoDB refuses pipelines that multiply a document, rather than aborting**:
  stages that copy a document several times each (`$map`, array and object literals, a `$let`
  variable read twice, many fields of a `$set` that read `$$ROOT`), repeated or nested, grew one
  document until the process aborted on a failed allocation (eleven `$set` stages of a four-element
  `$map` of `$$ROOT` did). What literals and `$map` hold and what a stage keeps of its
  expressions may now take 256 MiB for each document a stage computes, counted as the engine holds
  values (64 bytes a value, and what its data holds; what an expression only reads, such as an
  array `$filter` walks, is not counted), and `$unwind` may make 256 MiB of copies of one
  document; past that, `UnsupportedFeatureError`. Servers stream what stages make and take such
  pipelines ([#629](https://github.com/kalaspuff/bsonic/pull/629), [#581](https://github.com/kalaspuff/bsonic/issues/581)).

### Documentation

- **Hooks of `client.transaction()` writes run after the commit, outside the transaction**: the
  usage guide's audit-log recipe and the outbox of the repositories guide wrote their entry with
  `(context.session or context.client)`, "in the write's transaction, if any", but the writes of a
  `client.transaction()` block and of a batch writer give their hooks no session, and their
  `after_*` hooks run once the transaction committed: the entry was a write of its own, which a
  cancelled request or a failure lost, and an error of the hook came after the commit. The guides
  (usage, repositories, transactions) now say so, and show how to keep the entry in the
  transaction: register it in the block with the hook skipped for that write
  (`tx.without_hooks("audit")`), or write through `session.run_transaction()` and
  `session.model()` ([#608](https://github.com/kalaspuff/bsonic/pull/608), [#602](https://github.com/kalaspuff/bsonic/issues/602)).
- **Validators of defaulted fields in embedded models, when moving from another ODM**: the guide
  for moving from another ODM showed a `validate_default=True` base for document models only, and
  the natural port of an old library's embedded model, a plain `pydantic.BaseModel`, silently
  stopped running its validators of fields left to their defaults, changing what writes store. The
  guide now gives embedded classes a base of their own, says what it costs, and shows a check that
  lists every class whose validators cover a defaulted field that pydantic does not validate
  ([#630](https://github.com/kalaspuff/bsonic/pull/630), [#625](https://github.com/kalaspuff/bsonic/issues/625)).
- **A `PydanticModel` declares its indexes as `ClassVar[bsonic.Index]`**: pydantic's mypy plugin
  (`plugins = ["pydantic.mypy"]`) refuses every class attribute of a pydantic model without an
  annotation, so each `by_city = bsonic.Index("address.city")` written as the guides wrote it was an
  error ("Untyped fields disallowed"). The pydantic, modeling and moving-from-another-ODM guides and
  the pydantic example annotate them `ClassVar[bsonic.Index]` (and a shard key
  `ClassVar[bsonic.ShardKey]`), which bsonic declares as it does the bare form, and the typing suite
  runs mypy with pydantic's plugin on that form ([#631](https://github.com/kalaspuff/bsonic/pull/631), [#624](https://github.com/kalaspuff/bsonic/issues/624)).
- **Hashes that covered loaded references**: `bsonic guide moving-from-another-odm` has a checked
  recipe that dumps a model with each fetched reference replaced by its document's JSON, at any
  depth, for content hashes that an ODM computed over loaded references, and refuses a reference
  that is not fetched or whose document is gone rather than fall back to its id; the traps section
  says to compare recomputed hashes with stored ones on documents that hold references
  ([#636](https://github.com/kalaspuff/bsonic/pull/636), [#634](https://github.com/kalaspuff/bsonic/issues/634)).

## [0.7.2] - 2026-12-12

bsonic 0.7.2 is a release of fixes and no feature, from a security review of the library's own
code (what a value from a request can reach through each API, and how much a small input costs),
the fixes that followed it, and a review of those. It closes the holes that a value from a request
could use through updates, models, `from_document()` and raw documents (see Security), stops
error messages and events from quoting data, and brings the in-memory MongoDB closer to
servers in transactions, depth and time limits. Updates through a base's path now check each
model they write, a model keeps the order it wrote its unions in, and a loop that combines
conditions one at a time takes linear time.

**Upgrading from 0.7.1.** Nothing needs changing for code that works as it should; check these
(details below):

- **Some code that was let through is refused**, mostly with the errors that the same input
  gets elsewhere: `PydanticModel.model_validate()` of the fields bsonic sets (`created_at`,
  `updated_at`, `version`) through an `AliasPath` alias or with `from_attributes=True` raises
  `ValidationError`; an update action on a key of an `Any` field or of a dict field's value
  (`Profile.settings[key].set(...)`) raises `ValidationError` where a value on its path is an
  array (it used to read a key of digits as an index), and through `each()` or `where()` changes
  only the elements whose values are not arrays; `rename_from()` and `rename_to()` raise
  `ValueError` for the key of a field of a subclass; the keys of a document that a `@bsonic.upgrade`
  method returns are checked as the given document's are (`InvalidDocumentError`); an update through a
  base's path is checked against the type of each model it writes, and refused before any I/O
  where one of them declares the field narrower (`Sub.kind.set("zzz")`); `ResumeToken.from_text()`
  and `resume_after=` / `start_after=` raise `ValueError` for a token without `_data` text or with a
  key that starts with `$`.
- **Depth limits**: `bsonic.RawDocument(data)` refuses bytes nested more than 200 levels
  (`InvalidDocumentError`); the value of an update action is limited at its path's level, as
  `create()` and `save()` limit documents; conditions combined with `&` and `|` nested deeper
  than 100 levels raise `InvalidDocumentError` when they are combined (they raised
  `RecursionError` or failed when sent); a page cursor too deep for its query raises
  `InvalidCursorError` (`InvalidDocumentError` before); a stored document nested deeper than
  models read is a `DocumentDecodeError` of that document, which `on_decode_error()` applies to.
- **Error messages and events no longer quote data**: a read's `DocumentDecodeError` names the
  document's `_id` only when it is an `ObjectId`; refusals show `Profile.scores[…]` for the keys
  of dict fields, no longer quote undeclared keys, the value that chooses a union's member, a
  discriminator's error or the text that `ObjectId()` refused; `hook.failed` events and a
  middleware `Response`'s `repr()` carry no exception text or output. The values stay in the
  errors' attributes (`.id`, `.errors`). Tests and log parsers that match on message text need
  to follow.
- **`bsonic.strawberry` inputs**: the id of an input (and a field whose default comes from a
  factory such as `datetime.now`) is optional in the GraphQL schema with no default, and
  takes a new value for each input that leaves it out.
- **The in-memory MongoDB is stricter, as servers are**: in a transaction it refuses `explain`,
  `renameCollection`, `validate`, `collStats`, aggregations with `$out`, `$merge` and their kin,
  views and time series collections (263), a write concern on `create` and `createIndexes` (72),
  a command's own read concern and `killCursors` with a session; it refuses an insert nested
  past 200 levels (15), a string past 16 MiB from `$concat`, and a filter that outlives `max_time`
  or the client's `timeout` stops. A test that passed there and would fail on a server fails there
  too now.

### Security

- **A key of a value of any type is never read as an index of an array**: an update action on a
  key of an `Any` field, or of a `dict[str, Any]`'s value (`Profile.settings[key].set(...)`), was
  guarded by `{"$type": "object"}`, which an array of documents matches by its elements, and
  `each()` and `where()` paths had no guard: MongoDB read a key of digits (`"1000000"`, which a
  request may choose) as an index, overwriting an element or padding the array with nulls up to
  it (a document of megabytes from one small request). Such an action now needs every value of
  any type on its path that holds a key to be a document that is not an array (an update of one
  document raises `ValidationError` where one is an array), and through `each()` or `where()` it
  changes only the elements whose such values are not arrays. `F()` paths are as before ([#562](https://github.com/kalaspuff/bsonic/pull/562)).

- **An update action never stores a value nested deeper than a write of the document would**: the
  value of `set()`, `set_on_insert()`, `min()`, `max()` and the elements of `append()` and its
  kin were checked for nesting from their own top, whatever the level of their path, so one value
  from a request (`Item.box.data.set(value)` of an `Any` field inside an embedded document, or
  `Item.boxes.each().data.set(value)`) could store a document nested deeper than models read, and
  every model read of the collection then failed with `InvalidResponseError`, which
  `on_decode_error("skip")` did not catch. The value (and the constants of a computed value) is
  limited at its path's level, as `create()` and `save()` limit it, and raises
  `InvalidDocumentError`. A stored document nested deeper than models read is a
  `DocumentDecodeError` of that document, which `on_decode_error()` applies to ([#569](https://github.com/kalaspuff/bsonic/pull/569)).

- **A raw document nested thousands of levels deep is refused, never a crash**: a
  `bsonic.RawDocument` made of a few kilobytes of BSON nested a thousand levels or more, given to
  a command sent to a server (a filter, an update, a sort or a pipeline of `Collection`'s
  methods, `raw_filter()`, or inside a dict there), crashed the process with a stack overflow as
  the driver converted it. `RawDocument(data)` refuses bytes that nest documents and arrays more
  than 200 levels below their root (servers refuse them anyway), with `InvalidDocumentError`; a
  raw document inside a document counts its levels with those that hold it; and every document
  the driver converts is checked first, without recursion ([#568](https://github.com/kalaspuff/bsonic/pull/568)).

- **`PydanticModel.model_validate()` refuses the fields bsonic sets under a path alias and from
  attributes**: a request body could still set `created_at`, `updated_at` or `version` through a
  field's `validation_alias` that is an `AliasPath` (alone or among `AliasChoices`), whose value
  the check of input keys never looked for, and through `model_validate(obj, from_attributes=True)`
  of an object that holds them (a request body validated into a plain model with
  `extra="allow"`, a dataclass), which it never checked. `put()` kept such a `created_at`. Both
  are refused now with the `ValidationError` that a key of the input gets; an instance of a bsonic
  model, which is code, is taken from attributes as before ([#559](https://github.com/kalaspuff/bsonic/pull/559)).

- **An input type of `bsonic.strawberry` gives each new document an id of its own**: Strawberry
  calls a field's `default_factory` once, when the schema is built, and shows that value as the
  field's default, which GraphQL gives every request that leaves the field out. Every input of
  `bsonic.strawberry.input()` (or `type(is_input=True)`) with the id (`all_fields=True`, or
  `id: strawberry.auto`) therefore gave every new document the same id: `put()` replaced the
  document an earlier request had made, and `create()` failed with a duplicate key after the
  first. The schema also showed the next new id to anyone. Such a field (the id, or a field whose
  default comes from a factory such as `datetime.now`) is now optional in the schema, with no
  default: left out or `null`, it takes a new value of the model's factory for each input. A factory
  of an empty container (`list`, `dict`) keeps its default ([#557](https://github.com/kalaspuff/bsonic/pull/557)).

- **`rename_from()` and `rename_to()` refuse the keys of a subclass's fields**: on a polymorphic
  model, `Person.nick.rename_from("token")` checked only the fields of `Person`, so an update
  through the base could move the value of a field that a subclass declares (a `secret=True` one
  too) into another field, or overwrite it, and so could a rename inside an embedded document
  whose field holds an instance of a subclass. The key of a field of the model's subclasses, whose
  documents such an update writes, and of the subclasses of an embedded document, is now refused
  (`ValueError`) as a key of the model's own fields is ([#564](https://github.com/kalaspuff/bsonic/pull/564)).

- **`from_document()` checks the keys of the document that an upgrade returns**: a model's
  `@bsonic.upgrade` methods run when a document given to `Model.from_document()` (or a
  `PydanticModel`'s) does not fit, and what they returned was kept unchecked as the instance's
  stored document, so an upgrade that makes keys of values (a list of pairs into a dict) let keys
  that start with `$` or contain `.` reach what `put()` and `create()` write. They raise
  `InvalidDocumentError`, as in the given document ([#558](https://github.com/kalaspuff/bsonic/pull/558)).

- **bsonic's own error messages no longer quote values, ids or the keys of data**: as `errors.py`
  and the architecture promise, since messages end up in logs (an `ObjectId` `_id`, never personal
  data, is still named). A read's `DocumentDecodeError` named the document's `_id` whatever it was
  (now only an `ObjectId`; any other: "a document of db.coll; its _id is in .id"); the encoder quoted
  a `Decimal` it could not store exactly, a key holding NUL and the `repr()` of a key that is not a
  `str`; the paths of refusals showed the keys of dict fields and of `Any` values that a model
  writes or `from_document()` is given (`Profile.scores.ada@example.com: ...`, now
  `Profile.scores[…]: ...`, as reads already showed them); a `ChangeDecodeError` showed the keys of
  dict fields in the stored paths a change set; `bsonic.ObjectId(text)` quoted the text it
  refused; and the note of an `atomic=False` `find_one_and_delete()` whose outcome is unknown
  quoted the document's id (it now quotes an `ObjectId` only, never an id the application chose). The values stay in the errors' attributes (`.id`, `.errors`). A raw document's keys
  (`Collection.insert_one({...})`) are still shown: the application wrote them ([#567](https://github.com/kalaspuff/bsonic/pull/567), [#572](https://github.com/kalaspuff/bsonic/issues/572)).

- **`hook.failed` and a middleware's `Response` no longer carry payloads**: the event of a hook
  that raised, and its log line, held the exception's `repr()` and its traceback, whose message can
  quote a document or the server's error message (a hook that ran a query, say); they now name the
  exception's class and the frames it was raised in. `repr()` of a `bsonic.Response` showed its
  `output`, the documents the operation returned, which a middleware that logs responses wrote to
  its logs; it now leaves it out (`response.output` still holds them)
([#560](https://github.com/kalaspuff/bsonic/pull/560)).

### Bug fixes

- **An update through a base's path checks its value against the type of each model it writes**:
  where a model narrows a field of its base (`kind: Literal["a", "b"]` over the base's `kind: str`),
  `Sub.find(...).update(Base.kind.set("zzz"))` checked `"zzz"` against the base's `str` and wrote a
  value that `Sub` could not read back. Each update action is now built again through the path of
  every model the update reaches that declares the field with another type, and refused before any
  I/O as that path refuses it (`Sub.kind.set("zzz")`), on every update path: `find().update()`,
  `update_many()`, `find_one_and_update()`, updates by id or instance, batches and transactions.
  The update of a polymorphic base reaches its subclasses' documents too: a value that a subclass
  declares a narrower type for is refused there (update that subclass through `client.model()`);
  an update of one instance checks its own class only ([#555](https://github.com/kalaspuff/bsonic/pull/555), [#553](https://github.com/kalaspuff/bsonic/issues/553)).

- **A model names its unions and `Literal`s in the order it wrote them, and `ChosenBy` markers keep
  their own keys**: typing caches subscripted aliases and compares their arguments by equality, so
  a model that declares `Attr[int | str]` got the `Attr[str | int]` of a module imported before it,
  and its messages and `bsonic.schema_of()` named `str | int` (unions inside `Optional[...]`,
  `Annotated[...]`, `dict[...]` and `Literal` values too). bsonic now reads the order from the
  class's annotation text (with `from __future__ import annotations`, or on Python 3.14 and later).
  `bsonic.ChosenBy` markers that compared equal, such as one keyed by a `StrEnum`'s members named
  as their values and one keyed by those strings, or by `1` and `True`, could share one
  `Annotated[...]`, and a later model got the earlier marker's keys; markers now compare their
  keys' types too ([#554](https://github.com/kalaspuff/bsonic/issues/554)). Types that differ only in the order of their members or values (`int | str` and `str | int`,
  `Literal["a", "b"]` and `Literal["b", "a"]`, `P | Q` and `Q | P` of embedded documents) are one
  type, so a field that the documents of a union declare in different orders has one path
  (`Item.box.x`, its updates, `each()` paths and `expr.sum_of()`) ([#565](https://github.com/kalaspuff/bsonic/pull/565), [#554](https://github.com/kalaspuff/bsonic/issues/554)).

- **Combining conditions one at a time takes linear time, and nesting them too deep is refused**:
  `&` and `|` copied every part of the condition before them, so a loop such as
  `condition = condition & part` over the words of a search box took quadratic time (31 s for
  100,000 terms, blocking the event loop). It now takes linear time (0.2 s), and the filter is the
  same; `bsonic.and_(*conditions)` combines a list. Conditions alternated deeper than 100 levels
  (`|` inside `&` inside `|` ...), which no filter can hold when it is sent, raised a bare
  `RecursionError` when a few hundred levels or more compiled; they raise `InvalidDocumentError`
  as they are combined ([#579](https://github.com/kalaspuff/bsonic/pull/579), [#571](https://github.com/kalaspuff/bsonic/issues/571)).

- **A crafted page cursor too deep for its query raises `InvalidCursorError`**: `Query.after()` took a
  cursor whose sort value was a document nested so deep that the filter it goes in could not be
  sent (or raised `InvalidDocumentError` itself), and the read then failed with
  `InvalidDocumentError`, which a web API that answers 400 on `InvalidCursorError` turned into a
  500. A cursor that no read could send is refused by `after()`; one too deep for this query's
  conditions and scope, for the `$match` of a query with `join()` or for `explain()` is refused
  where the read sends it, also with `InvalidCursorError`. The cursor of a real page, sorted by a
  document nested up to the most that models read (92 to 96 levels), is taken as before ([#556](https://github.com/kalaspuff/bsonic/pull/556)).

- **A resume token without MongoDB's shape is refused before anything is sent**:
  `ResumeToken.from_text()` and `resume_after=` or `start_after=` of every `watch()` took any
  document, which the server refused with a `CommandError`, so a web API that hands tokens to its
  clients could not tell a client's bad token from a failure of the server. A token without its
  `_data` text, or with a key that starts with `$`, raises `ValueError` ([#563](https://github.com/kalaspuff/bsonic/pull/563)).

- **A child forked while other threads start event loops never hangs on its first call**: on
  free-threaded Python, bsonic's registry of event loops (a Python dict that each thread locks as
  its loop makes its first call) could be left locked by a thread that `fork()` did not copy, and
  the child then waited forever as it made its first call. A forked child now has a registry of
  its own ([#592](https://github.com/kalaspuff/bsonic/pull/592), [#586](https://github.com/kalaspuff/bsonic/issues/586)).

- **Error messages no longer quote an undeclared key, the value that chooses a union's member, a
  discriminator function's error or a few other values of data**: as `bsonic.errors` promises,
  since messages end up in logs. A model with `undeclared="forbid"` named the stored key it
  refused (now `[…]: a key that no field declares`; the `FieldError`'s path holds it); the
  refusals of a union chosen by another field (`chosen_by=`) quoted that field's value on reads,
  writes, update actions, upserts and pydantic input (now its type: `the document's kind is a str
  that chooses no member of Box | Crate`; a read's `FieldError` holds the value); a discriminator
  function that raised had its exception's text in the message, which now names its class, the
  exception being the error's `__cause__` (on reads too, through every read path), and the tag it
  gave is named by its type; so is an exception other than a `ValueError` or `TypeError` that a
  codec's `decode()` or `encode()` raised (`total: Money cannot read the stored value: it raised
  KeyError`, where it quoted `KeyError: 'cents'`); and a stored datetime Python cannot hold quoted its milliseconds, a
  stored reference quoted its model name and keys, a reference given as a dict of other keys
  quoted them, `bsonic.path()` quoted the name it refused (a request's sort field), a refused
  distance quoted it, and `bsonic.expr` refusals quoted their constants (now `Order.qty + a str`) ([#578](https://github.com/kalaspuff/bsonic/pull/578), [#572](https://github.com/kalaspuff/bsonic/issues/572)).

- **`bsonic.strawberry` refuses a `Literal` beside a `datetime` again**: since the `datetime` fix of
  0.7.1 ([#524](https://github.com/kalaspuff/bsonic/pull/524)), a `strawberry.auto` field whose type
  holds a pydantic datetime and a `Literal` (`datetime | Literal["never"]`, alone, optional or in a
  list) skipped the refusal of the `Literal` when the type was declared, and Strawberry failed when
  the schema was built instead. It is refused when the type is declared again. Its advice says that
  a GraphQL union holds object types only, so neither `str` nor an enum can stand beside the
  `datetime`: declare the field with a resolver of its own, or split the model's field in two ([#566](https://github.com/kalaspuff/bsonic/pull/566)).

- **The in-memory MongoDB refuses documents nested too deep, never a crash**: it stored a document
  of any depth that an insert gave it (a `RawDocument` holds one), and a later sort, group, index
  or update of the collection overflowed the stack and killed the process; a pipeline update
  (and an aggregation) whose stages nested a document deeper with each stage did the same. As
  MongoDB 7.0 and 8.0 do, an insert whose document nests more than 200 levels is refused as a
  command (`CommandError` 15, naming the document's `_id`), one whose elements stand more than 180
  levels deep as a write error (15), and a pipeline's result past 200 levels with `cannot convert
  document to BSON` (15); what a stage builds past 500 levels is refused before the next stage
  reads it, and a `$sort` or `$group` runs before the stages after it rather than beneath them,
  so that a pipeline of 1,000 stages no longer exhausts the stack. A `$sort` followed by a `$limit`
  and a larger `$skip` now sorts, and fails as the sort does, as servers do, where it returned
  nothing ([#573](https://github.com/kalaspuff/bsonic/pull/573)).

- **The in-memory MongoDB bounds what `$concat` and `$concatArrays` make**: an aggregation or a
  pipeline update whose stages each doubled a string or an array grew it without bound, until the
  process ran out of memory. `$concat` now refuses a string of 16 MiB or more with `16493`, as
  servers do (8.0's slot-based engine, which servers do not bound, refuses past 64 MiB), and
  `$concatArrays` refuses arrays past 64 MiB with `UnsupportedFeatureError` (servers take up to
  2 GiB) ([#574](https://github.com/kalaspuff/bsonic/pull/574)).

- **The in-memory MongoDB stops a command at its time limit, and bounds what its patterns take
  compiled**: the engine ran a command's filter to its end under the lock of the data, so neither
  `max_time` nor the client's `timeout` cut short a filter whose regular expression took a
  fraction of a second on each document (a `find` of 100 documents took 14 s), and each pattern
  could take up to 64 MiB compiled, so that an `$in` or `$or` of a hundred large patterns ran the
  process out of memory. A filter now stops at `max_time` with the server's `MaxTimeMSExpired`
  (50), and at the client's timeout with the client's own timeout error, after the match that runs;
  and compiled patterns may take 512 MiB at once, past which a pattern is refused with
  `UnsupportedFeatureError` ([#580](https://github.com/kalaspuff/bsonic/pull/580),
[#570](https://github.com/kalaspuff/bsonic/issues/570)).

- **The in-memory MongoDB answers commands in a transaction as servers do**: in a transaction,
  `create` of a collection that exists failed with 48 as servers do, but a view or a time series
  collection was created where servers refuse it (263, which aborts the transaction);
  `explain`, `renameCollection`, `validate`, `collStats`, `listDatabases`, `serverStatus` and
  the like ran or failed as unsupported where servers refuse them with 263 and the transaction
  goes on; an aggregation with `$out`, `$merge`, `$collStats`, `$indexStats`, `$currentOp`,
  `$listLocalSessions` and their kin failed as unsupported, without aborting the transaction,
  where servers refuse it with 263 and abort it; and `createIndexes` through
  `database.command()` was not implemented. It now runs, as on a server, in a transaction too: on
  a collection the transaction created and that holds no document, and refused with 263 (which
  aborts the transaction) on any other ([#576](https://github.com/kalaspuff/bsonic/pull/576), [#552](https://github.com/kalaspuff/bsonic/issues/552)).

- **The in-memory MongoDB refuses concerns and cursors of commands in a transaction as servers
  do**: in a transaction, `database.command()` ran a command's own read concern, which the driver
  refuses (`ValidationError`), and its write concern on `create` and `createIndexes`, which
  servers refuse with 72 (a write concern on a command that takes none was refused, but as the
  transaction's first command it still started the transaction, which servers never start);
  `killCursors` ran with a session, which the driver refuses; and a `getMore` of a cursor that
  does not exist (43) left the transaction going, where servers abort it ([#577](https://github.com/kalaspuff/bsonic/pull/577)).

- **The in-memory MongoDB names an element an update padded an array with as servers do**: an
  update that reached past the end of an array (`$inc` of `a.1` on `a: []`) and then traversed one
  of the nulls it padded the array with (`$rename` of `a.0.b`) was refused with error 28 naming
  the element by its index (`{0: null}`), where MongoDB 7.0 and 8.0 print it with no name
  (`{: null}`). The code and the outcome were the same ([#575](https://github.com/kalaspuff/bsonic/pull/575), [#543](https://github.com/kalaspuff/bsonic/issues/543)).

### Documentation

- **Every API that sends what it is given says how user input goes in**: `raw_update()`,
  `raw_pipeline()`, `Database.command()`, an index's `partial_filter`, the `watch()` methods and
  their `watch_raw_batches()` say that they send what they are given and where a value from user
  input goes (`$eq` in filters, `$literal` in expressions, never in keys); `cursor.sort()` and the
  guide say to take a sort field from a request from an allowlist, since the order tells the
  field's values; and the pydantic guide says that `put()` of a validated body replaces the
  document whose id the client gives ([#561](https://github.com/kalaspuff/bsonic/pull/561)).

## [0.7.1] - 2026-12-11

bsonic 0.7.1 is a release of bug fixes and documentation, from what the trial ports of 0.7.0 and the
fixes after them found: delete rules of a transaction's own writes, `async with
session.start_transaction()` entered twice, a field whose type takes `None` refused it,
refusals of a query built from an abstract base's path, `chosen_by=` keys that never choose,
`pydantic.JsonValue` fields, `typing.get_type_hints()` of bsonic's classes, `bsonic.ref_paths()`
through unions of embedded documents, a dict changed while it is written (a refusal where there
was a panic), mypy's reading of `Ref`, and the in-memory MongoDB, which now refuses, lists and
counts what servers do. No feature is new.

**Upgrading from 0.7.0.** Nothing needs changing for code that works as it should; check these
(details below):

- **Some code that was let through is refused**: a base's path of a field that a model declares
  again under another stored name, as an unrelated type or stored by a codec (`PostBase.title` in
  a query of `ArchivedPost`) raises `TypeError`; a field it only narrows keeps working
  ([#519](https://github.com/kalaspuff/bsonic/issues/519)); a `chosen_by=` key that its field
  refuses or changes raises `TypeError` when the class is created
  ([#520](https://github.com/kalaspuff/bsonic/issues/520)); `@property` over `@bsonic.stored`
  raises when the class is created ([#516](https://github.com/kalaspuff/bsonic/issues/516));
  entering one `session.start_transaction()` handle twice raises `RuntimeError`
  ([#505](https://github.com/kalaspuff/bsonic/pull/505)); `ref_paths(depth=)` refuses what is not an
  int. Each of them was a silent wrong result or a failure later in 0.7.0.
- **The in-memory MongoDB is stricter and lists collections as servers do**: `create` and
  `createIndexes` in a transaction whose read concern is not `"local"` (the default of
  `run_transaction()`, `client.transaction()` and `start_transaction()` is `"snapshot"`) fail with
  code 72, and `drop`, `collMod`, `count`, `listCollections` and other commands are refused in a
  transaction (263), as on MongoDB 7.0-9.0; a collection that a transaction creates is not listed
  before it commits ([#525](https://github.com/kalaspuff/bsonic/issues/525),
  [#504](https://github.com/kalaspuff/bsonic/issues/504)). A test that passed there and would
  fail on a server fails there too now: create the collections first (`ensure_indexes()`), or give
  the transaction `read_concern="local"`.
- **`client.transaction()` applies the delete rules of collections its own writes create**: a
  `"deny"` rule that let such a delete through now denies it, and cascades, nullifies and pulls that
  were left out run ([#503](https://github.com/kalaspuff/bsonic/pull/503)).
- **Messages changed wording** (the exception types stay): the refusals of the pytest plugin,
  `VersionConflictError` after `update(returning=False)` or `batch.update()`, `tx.check()` and
  `tx.save()` / `tx.update()` / `tx.delete()` of the same instance, and the hints of other ODMs'
  spellings. Tests that match on them need to follow.

### Changes in behaviour

- **The pytest plugin says why a unique constraint did not raise**: a test of the plugin's client
  that fails with `DID NOT RAISE UniqueConstraintError` (or `DuplicateKeyError`) gets a `bsonic`
  section that says which indexes `bsonic_index_modules` ensured (none, when it is not set) and
  what to change ([#514](https://github.com/kalaspuff/bsonic/issues/514)).

- **Refusals name the program's own writes**: `VersionConflictError` of a write after
  `update(returning=False)` or `batch.update()`, which leave the instance as it was, names them
  beside "another writer" ([#513](https://github.com/kalaspuff/bsonic/issues/513)); and
  `tx.check()` and a `tx.save()`, `tx.update()` or `tx.delete()` of the same instance are refused
  with the way to guard the write, `condition=` ([#516](https://github.com/kalaspuff/bsonic/issues/516)).

### Bug fixes

- **`client.transaction()` applies the delete rules of a collection that its own writes create**:
  since 0.7.0 a delete skips the rules of collections that do not exist, and asks
  `listCollections` outside the transaction, which does not list a collection that an earlier write
  of the same transaction created (`tx.create()` of the first document of a model, then
  `tx.delete()` of what it refers to). The cascade, nullify and pull of such a rule were left out,
  leaving references to deleted documents, and its `"deny"` rule let the delete through. The
  collections that the transaction writes to are no longer asked about (ADR 0059,
  [#503](https://github.com/kalaspuff/bsonic/pull/503)).

- **`async with session.start_transaction():` is entered once, and closes cleanly**: entering the
  same handle again inside its block was let through, and the inner block's exit committed, so the
  rest of the outer block ran outside any transaction (and its error aborted nothing); a handle
  that was awaited, then ended, took the session's next transaction for its own. Both now raise
  `RuntimeError`. A coroutine closed in the block (`GeneratorExit`, as when a task's coroutine is
  collected) raised `RuntimeError: coroutine ignored GeneratorExit` from the abort it awaited: it
  aborts in the background, as a cancelled block and `run_transaction()` do. The exit of a block
  still commits (or, on an error, aborts) whatever transaction is in progress, as PyMongo's block
  does, so a transaction the block started after committing its own is committed too
  ([#505](https://github.com/kalaspuff/bsonic/pull/505)).

- **A field whose type takes `None` of its own is no longer refused `None`**: 0.7.0's refusal of
  `None` in a field stored by a codec ([#478](https://github.com/kalaspuff/bsonic/issues/478))
  refused it where the type takes it: a recursive type alias whose `None` comes from an alias it
  names (`type Json = Scalar | list[Json] | dict[str, Json]` with `type Scalar = str | ... |
  None`), whose documents holding `null` were read but could not be written back, a generic alias
  given `None` in its argument (`Tree[int | None]`), and an enum with a member whose value is
  `None` (such fields also take a default of `None`). A `BeforeValidator` (or wrap or plain) in a
  type alias's metadata may turn `None` into a value, as one in the field's own `Annotated`
  metadata may, and the check of input reads the keys pydantic reads (a field's name too, when the
  input gives none of its aliases, since a call may validate by name). A generic alias with unhashable metadata in its
  argument (`Tree[Annotated[int, {}]]`) is no longer refused with a `TypeError` when the class is
  created ([#506](https://github.com/kalaspuff/bsonic/pull/506)).

- **A base's path of a field that the model declares again differently is refused**: a query,
  sort, projection, update or aggregation of a model took the path of an abstract base or a
  polymorphic base (`PostBase.title`) for a field the model declares again under another stored
  name, as another type (an unrelated document or reference target, or a type that only shares a
  BSON type, such as `UUID` and `bytes`) or stored by a codec, compiled it to the base's stored name and checked values against the base's type:
  a filter matched nothing in the model's documents, and an update wrote a value they could not
  read back (`DocumentDecodeError`). It raises `TypeError` naming the model's own path
  (`ArchivedPost.title`) before any I/O now; a field the model declares alike (another default)
  keeps working through the base's path, also where the model only narrows the field (`Literal["a",
  "b"]` or a `StrEnum` of `str`, `int` of `int | None`, a subclass of the embedded document, a
  reference to a subclass, a list of narrower elements)
  ([#519](https://github.com/kalaspuff/bsonic/issues/519)).

- **`bsonic.ref_paths()` lists the references inside unions of embedded documents**: a reference
  in a member of a union (`Attr[Image | Video]`, a list of them, a `chosen_by=` union, a pydantic
  union with a discriminator) was left out, though `fetch()` takes such paths, so a port that
  fetched `ref_paths()` loaded none of them. Each field name of the members is listed once, as
  `Post.attachment.owner`. `depth=` refuses what is not an int (`TypeError`), where `1.5` read as
  2 and `True` as 1 ([#507](https://github.com/kalaspuff/bsonic/pull/507)).

- **`chosen_by=` and `bsonic.ChosenBy` refuse a key that the field that chooses refuses or
  changes**: a key outside the field's bounds or constraints (`0` of a version with `ge=1`), or one
  its validation changes (`"A"` of a pydantic `str` that lowercases), never chooses its member, and
  the class was created without complaint. Each key now goes through the field's whole validation
  when the class is created, and such a key is refused with a `TypeError` that names it and the
  constraint ([#520](https://github.com/kalaspuff/bsonic/issues/520)). A key stands for a value of
  the field, so a strict enum or `Literal` of enum members is checked with the member of each key
  (`"grid"` for `Layout.GRID`), and such a class is taken as in 0.7.0.

- **A `PydanticModel` field of `pydantic.JsonValue` is taken**: the class was refused (`TypeError:
  discriminator= is for a union of embedded documents ...`), since pydantic's alias tells its
  members apart with a `Discriminator` of its own. It is stored as `bsonic.JsonValue` is, any JSON
  value as given, and pydantic still validates it
  ([#521](https://github.com/kalaspuff/bsonic/issues/521)).

- **A dict changed while it is written is refused, never a panic**: when keys were added to or
  removed from a dict while bsonic encoded it (by a codec's `encode()` that changes the document it
  is in, or by another thread under free-threaded Python), the write raised pyo3's
  `PanicException` ("dictionary changed size during iteration"), which `except Exception` does not
  catch; it now raises `InvalidDocumentError` naming the field, as Python's own iteration of the
  dict raises `RuntimeError`. Without the GIL, a dict is written from a copy of its items, so that
  another thread's change is refused or not seen, never a crash. With the GIL the check costs a
  read of the dict's size per item, and dicts encode as fast as in 0.7.0.

- **`typing.get_type_hints()` of bsonic's classes works**: it raised `NameError: name 'DocumentPlan'
  is not defined` for every `bsonic.Model` and `bsonic.Document` class (an annotation of their base
  that only type checkers could resolve), and `NameError` for `Attr`, `Path`, `Expression`,
  `Repository`, `HookContext`, `Request`, `Response`, `Collector`, `ReadPreference`,
  `WriteConcern`, `BinaryOptions`, `UseCodec`, `Code`, `MetricsSnapshot`, `RefPaths`,
  `ModelWatchOptions` and the classes of `bsonic.schema_of()`, whose annotations named types
  imported only for type checkers; and `FieldSchema`'s `type | None` annotations read its own
  `type` field. Tools that read a class's hints (documentation generators, dependency injection,
  serializers) hit it. `import bsonic` loads the same modules as before, and neither pydantic nor
  OpenTelemetry ([#522](https://github.com/kalaspuff/bsonic/issues/522),
  [#533](https://github.com/kalaspuff/bsonic/issues/533)).

- **A reference to an instance of a subclass fits a union of references under mypy**: mypy read
  `bsonic.Ref` as invariant, so `bsonic.Ref(book)` (a `Ref[Book]`, where `Book` subclasses `Item`)
  did not fit a field, argument or variable of `Ref[Item] | Ref[Member]`, nor a `Sequence[Ref[Item]]`,
  where pyright and pyrefly accepted it. `Ref` is covariant for all three now
  ([#510](https://github.com/kalaspuff/bsonic/issues/510)).

- **A `datetime` field of a `PydanticModel` is a GraphQL `DateTime` in `bsonic.strawberry`**: a
  plain `datetime` field (alone, optional or in a list) as `strawberry.auto` of
  `bsonic.strawberry.type()` or `input()` failed when the schema was built (`Unexpected type
  '<class 'pydantic.types.AwareDatetime'>'`), since bsonic declares such fields `AwareDatetime`. It
  is a `DateTime` now, as are fields declared with pydantic's other datetime types, and an input
  still refuses a naive one ([#508](https://github.com/kalaspuff/bsonic/issues/508)).

- **A raw cursor's `sort()` takes PyMongo's lists of names**: `cursor.sort(["name", "total"])` (a
  name alone is ascending) and `[name, direction]` lists, as PyMongo takes them, were refused with
  a `TypeError` ([#518](https://github.com/kalaspuff/bsonic/pull/518)).

- **`@property` over `@bsonic.stored` is refused when the class is created**: the class was created
  and the document written without the stored field, and reading the attribute raised `TypeError:
  'Stored' object is not callable`. The refusal says to leave `@property` out (on a `PydanticModel`,
  `@computed_field` goes directly over `@bsonic.stored`)
  ([#516](https://github.com/kalaspuff/bsonic/issues/516)).

- **Refusal hints no longer name a path or method that would misread**: the refusal of a sibling
  model's path named the path of their abstract base as "a path of both" even when one of them
  declares the field again under another stored name or type, where the base's path matches
  nothing in its documents or writes a value they cannot read; it is named only where both store
  the field as the base does. The hints of other ODMs' spellings name what bsonic spells for the
  path's type: `contains_any()` for membership in a list (`tags.in_`), and nothing where the
  method would refuse the field (`starts_with()` of a number, `contains_all()` of a str)
  ([#517](https://github.com/kalaspuff/bsonic/pull/517)).

- **The in-memory MongoDB refuses in a transaction what servers refuse**: it created collections
  (`create`) in a transaction whatever its read concern, where MongoDB 7.0 to 9.0 refuse `create`
  and `createIndexes` in a transaction whose read concern is not `"local"` (`"snapshot"`, the
  default of `run_transaction()`, `client.transaction()` and `start_transaction()`, or
  `"majority"`) with code 72 and abort it; and it ran `drop`, `dropDatabase`, `collMod`, `count`,
  `listCollections`, `listIndexes`, `dbStats`, `ping`, `hello` and `buildInfo` in a transaction (a
  `drop` at once, outside it), which servers refuse (263) and the transaction goes on. Code that
  passed its tests on the in-memory MongoDB and failed on a server now fails on both
  ([#525](https://github.com/kalaspuff/bsonic/issues/525)).

- **The in-memory MongoDB lists a collection that a transaction creates once it commits**:
  `listCollections` and `list_collection_names()` outside an open transaction listed the
  collections it had created (by a write, or an explicit `create`), which a server lists only once
  the transaction commits, and an explicit `create` in a transaction stayed when it aborted. Both
  are as on MongoDB 7.0-9.0 now ([#504](https://github.com/kalaspuff/bsonic/issues/504)).

- **The in-memory MongoDB counts a `$push` whose `$slice` removes what it pushed as a change**: a
  `$push` with `$each` and `$slice` that left an empty array empty (`{"$each": [x], "$slice": 0}`)
  was counted as not modified (`modified_count` 0), where MongoDB 7.0 and 8.0 count the document
  as modified, since it inserted elements. Found by the generated differential cases.

### Documentation

- **The guides' recipes run and type-check as strict projects copy them**: the FastAPI recipe of
  `bsonic guide usage` defines `get_client` and the `Db` alias at module level, which FastAPI
  resolves in a module with `from __future__ import annotations` (inside `create_app` every route
  answered 422, [#509](https://github.com/kalaspuff/bsonic/issues/509)); the filter grammar's
  converters return `object`, since mypy types a comparison with an `Any` operand as `Any` and
  `--strict` refused returning it ([#511](https://github.com/kalaspuff/bsonic/issues/511)); a
  model's own `delete()` passes `returning=` to `super().delete()` explicitly, which pyright's
  strict mode needs to type the result ([#512](https://github.com/kalaspuff/bsonic/issues/512));
  and the pydantic guide shows a type of your own with a codec (its stored form) and a pydantic
  schema (its JSON form, which `arbitrary_types_allowed=True` does not give)
  ([#515](https://github.com/kalaspuff/bsonic/issues/515)). The checked blocks marked `strict`
  are type-checked with `mypy --strict` too, as well as pyright's strict mode.

- The batches sections of `bsonic guide repositories` and `bsonic guide usage` say that
  `batch.update()` leaves the instance as it was, unlike `update()` and `tx.update()`, and to
  `refresh()` it before writing it again ([#513](https://github.com/kalaspuff/bsonic/issues/513)).
  `bsonic guide web-applications` shows how to run the service without a server, on the in-memory
  MongoDB, and the usage guide how to build a repository whose model is a string
  (`XRepository(client, X)`) ([#516](https://github.com/kalaspuff/bsonic/issues/516)).

### Performance

- **`fetch(through=...)` checks its paths for cycles in linear time**: the check walked every chain
  of references, which grows exponentially with the models: building `fetch()` of
  `ref_paths()`'s paths on 16 models that each refer to the later ones took 856 ms, and
  `ref_paths()` itself 5.5 s; they take 3.9 ms and 0.1 s.

## [0.7.0] - 2026-12-10

bsonic 0.7.0 comes from porting a production service to 0.6.0. It fixes what that port found:
`save()` never wrote what a validated read's validators changed, and a codec field handed `None` to
`encode()` where its type does not allow it. Code written for PyMongo's async API keeps its spellings
(`async with session.start_transaction():`, a raw collection's positional projection and cursor
`sort()`, `skip()` and `limit()`), and refusals name bsonic's spelling of what other ODMs write
(`ref.value.name`, `contains()`, `bsonic.raw_filter()`). New are `bsonic.ref_paths()`, which lists
the references of a model for `fetch()`, and an `int` or `str` field that chooses the member of a
union (`chosen_by=`).

**Upgrading from 0.6.** Check these (details below, under "Bug fixes" and "Features"):

- **`save()` writes what a validated read's validators changed**
  ([#477](https://github.com/kalaspuff/bsonic/issues/477)): the first `save()` of a document read
  through a `bsonic.PydanticModel` that pydantic validates (or a model that embeds one) may now write
  fields that 0.6.0 left alone (a value a validator normalized, a flag it derived, a default it filled
  in for a document stored before the field existed), with a new `version`. Tests that count writes or
  versions after a validated read, or that expect `bsonic.changed()` to be empty (also in
  `after_load`, `before_update` and `after_update` hooks), may notice, and `Client(unsaved_refs=...)`
  now reports a fetched reference whose validators changed it on the read. Exact models are unchanged.
- **A field stored by a codec refuses `None` when its type does not allow it**
  ([#478](https://github.com/kalaspuff/bsonic/issues/478)): `sku: Sku` (not `Sku | None`) whose
  schema or codec `validate()` takes `None` handed `None` to the codec's `encode()` in 0.6.0, and now
  the constructor, `model_validate()`, assignments and update actions (`set(None)`) refuse it
  (`ValidationError`), as does any write (`InvalidDocumentError` or `ValidationError`, where the
  codec's own error came before). Declare `Sku | None` to store `null`; fields of `Any` or `object`
  are as they were.
- **`Session.start_transaction()` returns a `bsonic.SessionTransaction`** instead of `None`
  ([#486](https://github.com/kalaspuff/bsonic/issues/486)), checks its options when it is called
  rather than when it is awaited, and warns when it is neither awaited nor entered and garbage
  collected (0.6.0's coroutine was never awaited, with Python's own `RuntimeWarning`).
  `await session.start_transaction()` works as before.
- **A delete asks `listCollections` once** about the collections its delete rules reach that the
  client has not found to exist ([#440](https://github.com/kalaspuff/bsonic/issues/440)): a test
  that counts or pins the commands of a delete sees that command, once for each such database, and
  the rules of a collection that does not exist are left out (a sharded cluster aborted the
  transaction for them).
- **Messages changed wording**, which tests that match on them need to follow (the exception types
  are the same, except where noted):
  - Reading, setting or deleting a field of a reference's target through a `Ref`
    (`order.customer.name`) raises an `AttributeError` that names `ref.value.name` and the fetch it
    needs ([#480](https://github.com/kalaspuff/bsonic/issues/480)); a `Ref` now has `__getattr__`,
    `__setattr__` and `__delattr__` hooks set from Python, which cost about 5 ns more per attribute
    read.
  - A list field compared with an element (`==`, `!=`) or a few (`is_in()`, `not_in()`) says to use
    `contains()` or `contains_any()` in its `ValidationError`
    ([#481](https://github.com/kalaspuff/bsonic/issues/481)).
  - A dict given where a condition goes, or a path given alone, raises the `TypeError` with new text
    ([#482](https://github.com/kalaspuff/bsonic/issues/482)), and the "did you compare two values"
    hint appears only for a `bool`.
  - Other ODMs' names of conditions on a path (`in_`, `nin`, `match`, `startswith`, `gte`, ...) get
    bsonic's name before the closest-name guess (`in_` suggested `min()`), and `bsonic.desc()`,
    `hashed()`, `text()` and `geosphere()` given a path say what to write
    ([#483](https://github.com/kalaspuff/bsonic/issues/483)).
  - A subclass that names another collection is refused with a message that fits its model
    (a `bsonic.PydanticModel` is shown `class Shared(bsonic.PydanticModel, abstract=True)`, where it
    was told to use `bsonic.Model`) and cites `bsonic guide modeling#the-same-shape-in-two-collections`; a path of a sibling model
    given to a query adds a hint with the path of their abstract base
    ([#484](https://github.com/kalaspuff/bsonic/issues/484)).
  - `bsonic guide --help` cites `patterns#soft-deletes`, where it cited a section that does not exist.

### Features

- **Refusals point code moved from other ODMs at bsonic's spellings**: a field of the target read or
  set through a `Ref` (`order.customer.name`) raises an `AttributeError` that names
  `ref.value.name` and the fetch it needs ([#480](https://github.com/kalaspuff/bsonic/issues/480));
  a list field compared with an element (`==`, `!=`) or a few (`is_in()`, `not_in()`) names
  `contains()` and `contains_any()` ([#481](https://github.com/kalaspuff/bsonic/issues/481)); a dict
  given where a condition goes names typed conditions and `bsonic.raw_filter()`, and a path given
  alone says to compare it ([#482](https://github.com/kalaspuff/bsonic/issues/482)); other ODMs'
  names of conditions on a path (`in_`, `nin`, `not_in_`, `match`, `startswith`, `ilike`, `gte`,
  ...) name bsonic's before the closest-name guess, and `bsonic.desc()` (and `hashed()`, `text()`,
  `geosphere()`) given a path names the field and, for a sort, `path.desc()`
  ([#483](https://github.com/kalaspuff/bsonic/issues/483)). The checks run on the error paths only.
- **`chosen_by=` and `bsonic.ChosenBy` take an `int` or a `str` field**, such as a schema version
  stored as an integer (`schema_version: int = 1` with `{1: ShippingV1, 2: ShippingV2}`): its values
  that choose are the mapping's keys, and a stored or written value outside them is refused as an
  unknown tag is, while the field keeps its type for the application, `bsonic.schema_of()` and
  `bsonic.strawberry` ([#485](https://github.com/kalaspuff/bsonic/issues/485)).

- **The refusal of a subclass that names another collection fits the model it is on**: a
  `bsonic.PydanticModel` is shown `class Shared(bsonic.PydanticModel, abstract=True)`, and the
  message cites `bsonic guide modeling#the-same-shape-in-two-collections`, which an installed bsonic
  prints, rather than paths of the repository. After the split, a query of one model given the
  other's path names the path of their abstract base, which is a path of both
  ([#484](https://github.com/kalaspuff/bsonic/issues/484)).

- **`Session.start_transaction()` works as `async with session.start_transaction():`**, as
  PyMongo's does: it returns a `bsonic.SessionTransaction`, which starts the transaction when it is
  awaited (as before) or entered, commits it when the block ends and aborts it when the block raises
  (`async with await session.start_transaction():`, PyMongo's async form, works too). A failed commit
  is not retried. Its options are checked when it is called, and one that is neither awaited nor
  entered warns when it is garbage collected, as a coroutine never awaited did
  ([#486](https://github.com/kalaspuff/bsonic/issues/486)).

- **Raw collections take PyMongo's positional projection and cursor options**: `find(filter,
  projection)`, `find_one(filter, projection)` and `find_raw_batches(filter, projection)` (and
  `find_one_and_update(filter, update, projection)`, `find_one_and_replace(filter, replacement,
  projection)`, `find_one_and_delete(filter, projection)`) take the projection positionally, and the
  cursors of `find()` and `find_raw_batches()` take `sort()`, `skip()` and `limit()` until they are
  first read (`users.find({}).sort("age", -1).limit(10)`), `RuntimeError` after. `cursor.sort()`
  takes field names and `1` or `-1` only, so that names and directions from a request are never read
  as operators ([#487](https://github.com/kalaspuff/bsonic/issues/487)).

- **`bsonic.ref_paths(Model)` lists every path of references of a model, level by level**, as
  `fetch()` takes them: `Order.find(client).fetch(*refs.paths, through=refs.through)` loads every
  reference the documents lead to, with the paths that would lead back to a model before them left
  out, as `fetch()` refuses them; `depth=` limits the levels. It is a step of a port from an ODM that
  loaded every reference with each read ([#488](https://github.com/kalaspuff/bsonic/issues/488)).

### Bug fixes

- **`save()` writes what a validated read's validators changed**: a `bsonic.PydanticModel` that
  pydantic validates on reads (or a model that embeds one) compared its saves with the document
  decoded and validated again, so a value its validators normalized, derived or filled in on the
  read was never a change, and the stored document stayed stale for ever (only `put()` wrote it).
  Saves now compare with the document as stored: `bsonic.changed()` lists those fields and
  `save()` writes them. An application notices the first `save()` of each such document writing
  them (with a new `version`), `changed()` listing them in `after_load`, `before_update` and
  `after_update` hooks, and `unsaved_refs=` reporting a fetched reference whose validators changed
  it; `update()` still lets them through, and exact models are unchanged
  ([#477](https://github.com/kalaspuff/bsonic/issues/477), [ADR 0062](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0062-what-a-validated-read-changes-is-saved.md)).

- **A field stored by a codec refuses `None` when its type does not allow it**: a field declared
  without `| None` (`sku: Sku`) whose type's own pydantic schema, or whose codec's `validate()`,
  takes `None` let `None` through, and the write handed it to the codec's `encode()`, which failed
  with whatever it raised (`'NoneType' object has no attribute 'value'`). The constructor and
  assignments now refuse it (pydantic's `ValidationError` on a `bsonic.PydanticModel`,
  `bsonic.ValidationError` on a native model), and so do writes and update actions, at any depth,
  with a message that names the field and the type to declare (`LineItem.sku: got None, which Sku
  does not allow: declare Sku | None to store None as null`). A field with a validator of its own
  that runs before its type's (`@field_validator(mode="before")`) may still turn `None` into a value;
  a `None` it leaves is refused by the write. Fields of `Any` or `object` still
  hand `None` to their codec ([#478](https://github.com/kalaspuff/bsonic/issues/478)).

- **A delete whose rules reach a collection that does not exist yet no longer runs its transaction again on a sharded cluster**: a sharded cluster aborts a transaction that touches a collection that
  does not exist (`TransientTransactionError`, 13388, "sharding status of collection ... is not
  currently known"), which bsonic's transaction answered by running again, once for each such
  collection (the model of a rule never written to, or given `ensure_indexes()`), and the `before_*`
  hooks of `hooks=True` rules ran in each attempt. A delete now asks `listCollections` once about
  the collections its rules reach that the client has not found to exist, and leaves the rules of
  those that do not exist out
  ([#440](https://github.com/kalaspuff/bsonic/issues/440), [ADR 0059](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0059-hooks-of-the-documents-a-delete-rule-reaches.md)).

### Documentation

- **The moving guide covers `validate_default`, which some ODMs turn on for every model**: a
  validator that fills a field from its `None` default stops running after a port to
  `bsonic.PydanticModel`, which follows pydantic's default (`False`). `bsonic guide
  moving-from-another-odm` says how to tell, shows the abstract base with
  `ConfigDict(validate_default=True)` in a checked example, and notes that it makes the models
  validated on reads and what that costs ([#479](https://github.com/kalaspuff/bsonic/issues/479)).

## [0.6.0] - 2026-12-10

bsonic 0.6.0 lets a model say more about what it stores: a reference to one of several models
(`Ref[A] | Ref[B]`), a union of documents that another field chooses (`chosen_by=`), views and time
series collections declared on models, files and delete rules that follow a document's deletion
(`owns_files=`, `hooks=True`), and typed sums over an array's elements. The in-memory MongoDB now
answers change streams, time series collections and views as the servers do, so tests of them need no
server. Building a query is up to twice as quick, and two review passes
over what 0.5.0 and this release add fixed the cases where a write, an upsert or a query did not do what
the code said. The changes that may break a caller are listed first.

**Upgrading from 0.5.0.** Check these (details below, under "Changes in behaviour" and "Bug fixes"):

- **A condition on a field that a subclass declares finds that subclass's documents only** when
  the query is of its polymorphic base
  ([#453](https://github.com/kalaspuff/bsonic/pull/453)): `Pet.find(Dog.toy == x)` no longer matches
  a `Cat` that stores a `toy` of its own, nor do updates, deletes, counts, `join(Dog.toy, ...)` and
  aggregation matches through `Pet`. To match the stored field whatever the entity, use
  `bsonic.F("toy")`.
- **An update through a polymorphic base whose action writes a field that a subclass declares is
  refused** ([#469](https://github.com/kalaspuff/bsonic/pull/469)):
  `Pet.find(...).update(Dog.toy.set(x))` (and `update_many()`, `find_one_and_update()`, `update()` of a
  base instance or by id, batches, a transaction's `update_many(..., model=Pet)`) raises
  `ValueError` before anything is sent; update through `client.model(Dog)`.
- **A pydantic field that defaults to `None` declares `None` in its type**
  ([#360](https://github.com/kalaspuff/bsonic/pull/360)): `n: int = None`, `tags: list[str] = None`
  or `due: datetime = None` on a `bsonic.PydanticModel` (or a pydantic model it embeds) is refused
  when the class is created; write `int | None` (or give the field pydantic's `validate_default=True`
  and a validator that turns `None` into a value).
- **An upsert with an action on a key of a dict with `max_length=` is refused, by id too**
  ([#456](https://github.com/kalaspuff/bsonic/pull/456)):
  `update(id, Doc.labels["c"].set(3), upsert=True)` raises `ValueError`, as MongoDB refuses the
  guard that counts the dict's keys in an upsert's filter: create the document first and update it
  without `upsert=True`. So is such an action on a dict that an array holds
  (`Doc.shelves[0].labels["c"]`, `each()`, `where()`), when it is built.
- **An upsert by filter whose action a guard checks needs a unique index of its equalities**
  ([#419](https://github.com/kalaspuff/bsonic/pull/419),
  [#442](https://github.com/kalaspuff/bsonic/pull/442)):
  `update_many(User.email == e, User.visits.increment(), upsert=True)` with `visits` bounded by
  `le=` (or an `append()` under `max_length=`, or any action on a key of a dict field,
  `User.counts["de"].increment()`, which needs the dict) is refused with `ValueError` unless a unique
  index holds `email`; declare `field(unique=True)` (and run `ensure_indexes()`), or create the
  document first with `get_or_create()` and update it without `upsert=True`. An equality with `None`
  of an optional unique field (or with `[]` of a list) does not count: its index leaves those
  documents out. Any upsert that `pull()`s, `discard()`s or pops a required field that nothing else
  sets, or `append()`s fewer elements than its `min_length=`, or sets a key of a dict under
  `min_length=` ([#444](https://github.com/kalaspuff/bsonic/pull/444)), is refused too: the document
  it inserted could not be read, or broke the bound.
- **`get_or_create()` by an empty list of a unique list field is refused**
  ([#451](https://github.com/kalaspuff/bsonic/pull/451)): `get_or_create(Bundle.skus == [], ...)`
  raises `ValueError`; give the field an element, or look the document up with `find_one()` and
  `create()` it where callers cannot race.
- **An increment, append or other action that reads a field with `read_names=` needs the document
  under the field's key** ([#467](https://github.com/kalaspuff/bsonic/pull/467)):
  `points.increment()` (or `append()`, `max()`, `pull()`, ...) of a document that still holds the
  field under an old name (`{"pts": 7}`) raises `ValidationError` (`update()`) or leaves it as it is
  (`update_many()`), and an upsert by filter of such an action
  (`update_many(Score.key == k, Score.points.increment(), upsert=True)`) is refused unless a unique
  index holds the filter's equalities; `save()` the documents read (which moves the value to the
  field's key), or `set()` the field, first.
- **Calls that 0.5.0 took raise now when the class, query or update is built**, with a message that
  says what to write instead:
  - `expr.year()`, `month()`, `day()` and the other date parts and `expr.date_diff()` with
    `timezone=` of a `date` field raise `TypeError`
    ([#359](https://github.com/kalaspuff/bsonic/pull/359)): leave out `timezone=`, or store a
    `datetime`.
  - `bsonic.text_search()` under `|` beside a condition that no index answers (a comparison of two
    fields or of a computed value, `!=` of an expression, an array's size, `~` of an `|` of several
    conditions) raises `TypeError` ([#362](https://github.com/kalaspuff/bsonic/pull/362),
    [#397](https://github.com/kalaspuff/bsonic/pull/397)); MongoDB refused it when it was sent.
  - `sort(bsonic.text_score())` and `project(..., score=bsonic.text_score())` after `group()` raise
    `TypeError` ([#365](https://github.com/kalaspuff/bsonic/pull/365)): project the score into a field
    before `group()`.
  - A native `bsonic.Document` or `Attr[...]` inside a pydantic model raises `TypeError` instead of
    pydantic's `PydanticSchemaGenerationError` ([#377](https://github.com/kalaspuff/bsonic/pull/377)).
  - An update action on a part of a member of a union told apart by a function
    (`Discriminator(function)`), and an action that stores a member that the function would read back
    as another, raise `TypeError` or `ValidationError` ([#392](https://github.com/kalaspuff/bsonic/pull/392),
    [#382](https://github.com/kalaspuff/bsonic/pull/382)): set the member whole, or change the
    instance and `save()` it.

  And these change what a call does or says at another moment:
  - A write of an instance (`create()`, `put()`, `save()`) that a union's discriminator function would
    read back as another member raises `ValidationError` when it is made
    ([#363](https://github.com/kalaspuff/bsonic/pull/363)).
  - With `Client(unsaved_refs=...)`, only a `create()`, `put()` or `save()` of a referenced instance
    counts as saving it ([#366](https://github.com/kalaspuff/bsonic/pull/366)): a `delete()` of it no
    longer lets the holder's write through, and the write is refused as it is when nothing saved it.
  - `update()` of a computed value (`Model.x.set(expression)`) raises `ValidationError` for a stored
    document that lacks a field the expression reads, where it stored `null`
    ([#443](https://github.com/kalaspuff/bsonic/pull/443)); `update_many()` leaves such a document as
    it is.
  - An update of a part of one member of a union (`User.payment.last4.set("1234")`, `last4` a field of
    `Card` alone) of a document that holds another member raises `ValidationError` (`update()`) or
    leaves the document as it is (`update_many()`), where it stored a key that reads ignore
    ([#457](https://github.com/kalaspuff/bsonic/pull/457)); `increment()` and `append()` of a field
    that a document lacks (stored before the field had a default) raise `ValidationError` where the
    amount or elements alone would break a bound of the field, and go through where they would not
    ([#460](https://github.com/kalaspuff/bsonic/pull/460)).
  - A `PydanticModel` whose annotations name a class defined later refuses naive datetimes from its
    first instance ([#400](https://github.com/kalaspuff/bsonic/pull/400)), where it took them until a
    repository first used it.
  - The in-memory MongoDB answers `writeConcern` on commands that do not write with `CommandError`
    72 when the command is sent, as servers do ([#432](https://github.com/kalaspuff/bsonic/pull/432)):
    leave `writeConcern` out of reads.

### Features

- **A reference to one of several models** ([#385](https://github.com/kalaspuff/bsonic/pull/385), [#156](https://github.com/kalaspuff/bsonic/issues/156)): `target: Attr[bsonic.Ref[Post] |
  bsonic.Ref[Photo]]` (pydantic: `bsonic.Ref[Post] | bsonic.Ref[Photo]`), alone, optional or in
  lists, stores `{"model": "Post", "id": ...}` and reads back the `Ref` of its model. Conditions and
  updates compare the model and the id at once, `Comment.target.refers_to(Photo)` filters by model,
  `fetch()`, `fetch_refs()` and `Query.fetch()` read one query per model, delete rules apply to
  every model of the union, and `schema_of()` shows the kind `"refs"` with its `models`. An id alone
  is refused, since it does not say which model
  ([ADR 0056](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0056-a-reference-to-one-of-several-models.md)).

- **Joins, lookups and GraphQL unions of a reference to one of several models** ([#429](https://github.com/kalaspuff/bsonic/pull/429), [#387](https://github.com/kalaspuff/bsonic/issues/387)):
  `Comment.find(client).join(Comment.target, Photo.url == url)` and an aggregation's
  `lookup(Comment.target, into="target")` look up each model of the union with a `$lookup` of its
  own and keep what a reference names by its model and its id together; a join's conditions are on
  the model whose fields they name, and the loaded value is typed as the union of the models.
  `bsonic.strawberry`'s `refs={"target": (PostType, PhotoType)}` makes such a field a GraphQL union
  of the types, read through the request's loaders. A plain pydantic model that a model embeds
  holds such a union when its annotation carries the new `bsonic.RefUnion()` mark
  (`Annotated[Ref[Post] | Ref[Photo], bsonic.RefUnion()]`), which validates and dumps it as one
  value ([ADR 0060](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0060-joins-of-a-union-of-references.md)).

- **A union of documents whose member another field chooses** ([#383](https://github.com/kalaspuff/bsonic/pull/383)): `content: Attr[Grid | Stack] =
  field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))` (pydantic: `Annotated[Grid | Stack,
  bsonic.ChosenBy("layout", {...})]`) reads a stored document as the member that the `layout`
  field of the same document names, wherever it is stored, with nothing more stored. The field is
  declared before the union, as a `Literal` or an enum, and each of its values names a member;
  the class is refused when it is created otherwise. Writes of instances and update actions that
  store a holder whole refuse a member the field does not choose; an update sets both together
  (checked) or one alone, guarded by the stored field. pydantic validation builds the chosen member
  from a dict of input. `schema_of()` shows it as `FieldSchema.chosen_by`
  ([#325](https://github.com/kalaspuff/bsonic/issues/325)).

- **Views declared on models, created by `ensure_indexes()`** ([#376](https://github.com/kalaspuff/bsonic/pull/376)): `class ActiveProduct(bsonic.Model,
  collection="active_products", view_on=Product, pipeline=lambda products:
  products.match(Product.active == True))` declares a view, whose pipeline is built with the
  source's typed aggregation (or given as `bsonic.raw_pipeline([...])`). `ensure_indexes()`,
  `plan_indexes()`, `verify_indexes()` and `bsonic ensure-indexes` create it, report it
  (`report.created_collections`, `report.modified_collections`, `bsonic.CollectionEntry`), change
  its pipeline in place with `modify=True`, and raise the new `bsonic.CollectionMismatchError` for
  a view that differs or is missing (`verify_indexes()`) or a collection of its name. The view's
  model reads like any model, and its writes and change streams are refused with a `TypeError`
  before any request, naming the model to write through; indexes, shard keys and delete rules on
  it are refused when the class is created. The in-memory MongoDB answers views as a server does
  ([ADR 0053](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0053-time-series-collections-and-views-declared-on-models.md),
  [#155](https://github.com/kalaspuff/bsonic/issues/155)).

- **Time series collections declared on models, created by `ensure_indexes()`** ([#379](https://github.com/kalaspuff/bsonic/pull/379)): `class
  Reading(bsonic.Model, collection="readings", timeseries=bsonic.TimeSeries("taken_at",
  meta_field="sensor", granularity="minutes", expire_after=timedelta(days=30)))` declares one.
  `ensure_indexes()` creates it before its indexes (a first insert would create a plain
  collection), reports it as a `CollectionEntry` of kind `"timeseries"`, changes its expiry, a
  coarser granularity or a longer bucket span with `modify=True`, and raises
  `CollectionMismatchError` for what MongoDB cannot change; `verify_indexes()` refuses one that is
  missing or differs. The writes MongoDB refuses on one are refused before any request with a
  `TypeError` that says what to do instead (`put()`, a `save()` or `update()` of a stored document,
  `find_one_and_*()`, `get_or_create()`, `delete()` without `returning=False`, an `update_many()`
  of other fields than the meta field, writes in a transaction but the delete of one document),
  and so are, when the class is created, unique, text and TTL indexes, `version()`,
  `updated_at()`, a shard key and delete rules other than `"deny"`. The in-memory MongoDB stores
  one as a plain collection with its options and refuses what MongoDB refuses, with its codes
  ([ADR 0053](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0053-time-series-collections-and-views-declared-on-models.md),
  [#155](https://github.com/kalaspuff/bsonic/issues/155)).

- **Files that documents own** ([#425](https://github.com/kalaspuff/bsonic/pull/425), [#287](https://github.com/kalaspuff/bsonic/issues/287)): `file_id: Attr[bsonic.ObjectId] =
  field(owns_files="attachments")` (pydantic: `Annotated[..., bsonic.OwnsFiles("attachments")]`),
  on a field of GridFS file ids (`ObjectId`, `str`, `int` or `uuid.UUID`, optional or in a list),
  has every delete of the model layer delete the files of the documents it deletes, once the delete
  is applied: `delete()`, `delete_many()`, `find_one_and_delete()`, `tx.delete()`, and the cascades
  of delete rules that reach such documents, which read the file ids with the ids they read anyway.
  The files go after the transaction commits (an abort keeps them), and a model whose only rules are
  its files deletes without a transaction. A file that cannot be deleted then is left behind and
  reported with a `gridfs.files_left` event; `rules=False` leaves the files
  ([ADR 0058](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0058-files-that-documents-own.md)).

- **Delete rules that run the hooks of the documents they reach** ([#426](https://github.com/kalaspuff/bsonic/pull/426), [#287](https://github.com/kalaspuff/bsonic/issues/287)):
  `field(on_delete="cascade", hooks=True)` (pydantic: `bsonic.OnDelete("cascade", hooks=True)`)
  runs the `before_delete` and `after_delete` hooks of the documents a cascade deletes, and with
  `"nullify"` or `"pull"` the `before_update` and `after_update` hooks of the documents the rule
  changes, the model's and the client's. The rule reads those documents whole, in the delete's
  transaction; `before_*` hooks run before the rule writes anything of theirs (one that raises
  aborts the delete), `after_*` hooks once the delete applied (after bsonic's transaction commits),
  for the documents deleted only. `without_hooks()` and `rules=False` skip them, `schema_of()`
  shows `FieldSchema.on_delete_hooks`, and `hooks=True` with `"deny"` or without a rule is refused
  when the class is created
  ([ADR 0059](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0059-hooks-of-the-documents-a-delete-rule-reaches.md)).

- **Change streams on the in-memory MongoDB** ([#420](https://github.com/kalaspuff/bsonic/pull/420), [#421](https://github.com/kalaspuff/bsonic/pull/421)): `watch()` on a client of
  `bsonic.testing.memory_client()` (a collection's, a database's, the client's, and a model's) works
  as on a replica set of 7.0 or 8.0, so tests of change streams need no server. The store records
  what its writes change from its first stream on (the most recent 64 MiB; an older resume point
  fails with `ChangeStreamHistoryLost`, 286), and its events are the server's: their fields and
  order, update descriptions, the cluster times that a transaction's changes or a batch of inserts
  or deletes share, pre- and post-images, invalidations, `resume_after`, `start_after` and
  `start_at_operation_time`, the stages a stream takes and the errors of those it refuses, and
  events over 16 MiB split, and with `show_expanded_events=True` the creations, indexes and
  `collMod`s of collections, views and time series collections, with `collectionUUID`. Resume
  tokens are its own, and another store's is read as a server reads another deployment's (280 at
  the first event after its cluster time; a batch's resumes from that time). Differential cases compare its events with those of 7.0 and 8.0 replica sets
  ([ADR 0057](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0057-change-streams-in-the-in-memory-mongodb.md)).

- **`field(discriminator=function)` on native models** ([#367](https://github.com/kalaspuff/bsonic/pull/367)): a union of embedded documents stored
  without a tag field is told apart by a function that returns the class of a stored document,
  given it as a dict of its stored names and values, as pydantic models do with
  `Discriminator(function)`. Nothing is stored to tell the members apart; a document the function
  gives no member of fails to read, and a write refuses an instance that would read back as another
  member, naming the field ([#325](https://github.com/kalaspuff/bsonic/issues/325)).

- **`expr.sum_of()`: typed sums over the elements of an array** ([#380](https://github.com/kalaspuff/bsonic/pull/380)): `Order.total.set(expr.sum_of(Order.lines,
  Line.qty * Line.unit_price) + Order.fee)` has MongoDB compute an order's total from its lines
  (`$sum` of a `$map`), which needed a raw pipeline. The value reads each element's fields, by the
  element class's paths or a function's element (`lambda line: ...`), its constants are
  `$literal`s, and type checkers follow the types; `expr.sum_of(Order.scores)` sums a list of
  numbers. Null values count nothing and a missing array sums to 0, so the sum is never `None`. It
  goes in `set()` (whose field bounds are guards), comparisons, `project()`, `group()` and the
  accumulators, and the in-memory MongoDB runs it. Building an expression also no longer compiles its
  operands for error messages it does not raise: a `set()` of the sum of two fields builds in about
  two thirds of the time ([#369](https://github.com/kalaspuff/bsonic/issues/369), [ADR 0054](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0054-sums-over-the-elements-of-arrays.md)).

- **`bsonic.strawberry` `refs=` takes native targets** ([#381](https://github.com/kalaspuff/bsonic/pull/381)): a reference to a native model
  (`bsonic.Model`) becomes its object type with `refs={"venue": (VenueType, VenueType.of)}`, a
  Strawberry type written by hand and the function that builds it from the document, read through
  the request's loaders as pydantic targets are (one query per model for the request). The refusal
  of a native target without a function says so ([#370](https://github.com/kalaspuff/bsonic/issues/370)).

- **The in-memory MongoDB computes `$objectToArray`** ([#455](https://github.com/kalaspuff/bsonic/pull/455)), which it refused by name: a document
  becomes an array of `{k, v}` documents, one for each field in order, `null` and missing give
  `null`, and what is not a document fails with the server's error (40390, and 5153215 where
  MongoDB 8.0 runs a `$group` in its slot-based engine), in pipelines and `$expr` filters alike.
  Differential cases check it against MongoDB 7.0 and 8.0.

### Changes in behaviour

- **A condition on a subclass's own field, through a query of its polymorphic base, is scoped to
  that subclass's entities** ([#453](https://github.com/kalaspuff/bsonic/pull/453), [#436](https://github.com/kalaspuff/bsonic/issues/436)). Two
  subclasses may store fields of the same name and different types (`Dog.toy: Ref[Ball]`,
  `Cat.toy: Ref[Mouse]`); `Pet.find(Dog.toy == Ref(Ball, 1))` compiled to `{"toy": 1}` and found
  the cat whose mouse 1 it is, `update()` and `delete()` through that query changed it, and
  `join(Dog.toy, Ball.color == "red")` returned it with its toy unloaded. Each condition on a field
  that a subclass declares now carries the type attribute beside it (`{"toy": 1, "kind": {"$in":
  ["dog"]}}`: the entities of the class that declares the field, and of its subclasses), where it
  stands, so `~(Dog.toy == x)` finds every pet but a dog with that toy, and `Dog.toy != x` the dogs
  whose toy is another. Fields the base declares, the subclass's own queries, `F()` paths and
  models without subclasses compile as before; aggregation `lookup()`s of such a field keep what
  they find for that subclass's documents only
  ([ADR 0061](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0061-conditions-on-a-subclass-field-through-its-base.md)).

- **An update action on a subclass's own field, through its polymorphic base, is refused**
  ([#469](https://github.com/kalaspuff/bsonic/pull/469), [#454](https://github.com/kalaspuff/bsonic/issues/454)).
  `Pet.find(Pet.name == "tom").update(Dog.toy.set(Ref(Ball, 1)))` set `toy` on every pet the filter
  found, the cat Tom too, whose `toy` is a `Ref[Mouse]`: it then read back as a reference to mouse
  1, or failed to decode where the types differ. An update through a repository of the base
  (`find().update()`, `update_many()`, `find_one_and_update()`, `update()` of a base instance or by
  id, batches and transactions) whose actions write a field that only a subclass declares now
  raises `ValueError` before any I/O, pointing to the subclass's repository (`client.model(Dog)`),
  even where the filter narrows to dogs. Fields the base declares, reached through a subclass
  (`Dog.name`), and `F()` paths are taken as before.

- **`get_or_create()` refuses an equality of a unique list field with an empty list** ([#451](https://github.com/kalaspuff/bsonic/pull/451), [#446](https://github.com/kalaspuff/bsonic/issues/446)). The
  unique index of a list field holds only the documents with an element, so it never refused the
  second of two callers that raced with `get_or_create(Bundle.skus == [])`, and each created a
  document. It now raises `ValueError` before anything is sent, as a comparison with `None` does.

- **An upsert no longer inserts a second document beside one that a guard skips, nor one that
  the model refuses**
  ([#419](https://github.com/kalaspuff/bsonic/pull/419), [#442](https://github.com/kalaspuff/bsonic/pull/442)).
  An action whose bound or `max_length=` bsonic checks in the update's filter
  (`increment()` of a field with `le=`, `decrement()` with `ge=`, `append()` with `max_length=`,
  an action on a key of a dict field, which needs the dict) made `update_many()` and `find_one_and_update()` with `upsert=True` miss a document that the
  filter found and the check skipped, and insert another beside it, with the amount of the
  increment as its value even where that broke the bound (`visits=-1`). Such an upsert is now refused with `ValueError` before
  anything is sent, unless the filter's equalities hold the fields of a unique index, whose index
  refuses the second document (`UniqueConstraintError`; an equality with `None` of an optional
  unique field, or with `[]` of a list, does not count, as the index leaves those documents out); an update by id already raised
  `ValidationError`. What any upsert inserts from its actions is checked against the field too:
  `increment(1)` of a field with `ge=3` is refused, as it would insert 1; so is `append(["z"])` of a
  field with `min_length=2`, which would insert one element; and `pull()`, `discard()` or a pop of
  a required field that nothing else sets, which inserted a document without it that every read
  refused with `DocumentDecodeError`.

- **A pydantic field whose default is `None` while its type does not allow `None` is refused when
  the class is created**, as native models and codec fields (0.5.0) already were: pydantic checks no
  default, so the instance held `None` and the write failed far from the declaration
  (`InvalidDocumentError: Order.n: expected int, got NoneType`). A type that allows `None`
  (`int | None`, `Optional[int]`, a union or a type alias with `None`, `Any`) takes it, and a field
  whose default pydantic validates (`validate_default=True`, of the field or the model) is left to
  its validators. An id that defaults to `None` (`id: str = None`) is refused too: an id cannot be
  `None` ([#348](https://github.com/kalaspuff/bsonic/issues/348)).

- **The GeoJSON constructors take positions as lists for type checkers**: `geo.Polygon([[10.7, 59.9], ...])`,
  `LineString`, `MultiPoint` and `MultiLineString` checked lists of two numbers at runtime, but their
  types took only `tuple[float, float]` positions, so pyright, mypy and pyrefly refused the positions
  of a JSON body (`list[list[float]]`). They take any sequence of numbers now (`Sequence[float]`),
  as the runtime does ([#368](https://github.com/kalaspuff/bsonic/issues/368)).

### Bug fixes

- **The in-memory MongoDB refuses a write concern on a command that does not write**:
  `database.command({"listCollections": 1, "writeConcern": {"w": "majority"}})` (and `count`,
  `distinct`, `listIndexes`, `listDatabases`, `dbStats`, `ping`, `hello`, `buildInfo`) was answered,
  where MongoDB 7.0 to 9.0 fail with `CommandError` 72, "Command does not support writeConcern", so
  a test passed on the in-memory MongoDB and the same code failed on a server. It is refused as a
  server refuses it; `create`, `collMod`, `drop` and `dropDatabase` still take one
  ([#432](https://github.com/kalaspuff/bsonic/pull/432), [#422](https://github.com/kalaspuff/bsonic/issues/422)).
- **The in-memory MongoDB undoes the collections an aborted transaction created** ([#421](https://github.com/kalaspuff/bsonic/pull/421)): a write in a
  transaction that created its collection left the collection behind when the transaction
  aborted, listed by `list_collection_names()`. It is now gone with the transaction, as on a
  server, and the next write creates it again (with a new UUID, and a `create` event for streams
  that show expanded events). A collection that another write stored a document in meanwhile stays.
- **A native `bsonic.Document` or `Attr[...]` in a pydantic model is refused with what to write**:
  `lines: list[Line]` of a native document in a `PydanticModel` (or a plain pydantic model), and
  `qty: Attr[int]` in a pydantic model, failed with pydantic's `PydanticSchemaGenerationError`, which
  advised `arbitrary_types_allowed=True`. They now raise `TypeError` when the class is created,
  naming the field: embed a pydantic model (`class Line(pydantic.BaseModel)`) with fields of plain
  types (`qty: int`), refer to a native `bsonic.Model` with `bsonic.Ref[...]`, or declare the model
  that holds it a native one throughout. A model with `arbitrary_types_allowed=True` still holds
  native documents as they are ([#377](https://github.com/kalaspuff/bsonic/pull/377), [#372](https://github.com/kalaspuff/bsonic/issues/372)).
- **Update actions keep the value of a field read under an old name**: a field with `read_names=`
  reads an old key where a document lacks its key, but an update operator changed the field's key
  alone: of a document stored before the rename (`{"pts": 7}`), `points.increment()` stored
  `points=1` beside it and every read gave 1, losing the 7; `append()` lost the old list the same
  way, and `remove()` left the old key, which reads then took rather than the default. Actions
  whose result depends on the stored value now carry a guard that the document holds the field's
  key or none of its old keys (an update of such a document raises `ValidationError`, saying to
  `set()` the field or `save()` the document first), and `remove()` unsets the old keys too.
  Through `each()` or `where()`, which a filter cannot name, nothing changes
  ([#467](https://github.com/kalaspuff/bsonic/pull/467), [#446](https://github.com/kalaspuff/bsonic/issues/446)).
- **`bsonic.strawberry` says what to do with a native model**: `refs={"customer": CustomerType}`
  whose target is a native `bsonic.Model` advised `@bsonic.strawberry.type(model=Customer)`, which
  refuses native models, so the two messages sent the reader in a circle. Both now say that
  `bsonic.strawberry` takes `PydanticModel`s, and give the two ways on: declare the target a
  `PydanticModel`, or keep the reference a `strawberry.Private` field and resolve it with
  `ref_loader(convert)` ([#374](https://github.com/kalaspuff/bsonic/pull/374), [#368](https://github.com/kalaspuff/bsonic/issues/368)).

- **`text_score()` after `group()` is refused when the aggregation is built**: `sort(bsonic.text_score())`
  and `project(Hit, score=bsonic.text_score())` checked only that the aggregation started with a text
  search, but `$group` makes documents without the score, after which MongoDB sorts by nothing and
  projects no score (so `Hit.score` failed the read). They now raise `TypeError` after `group()`:
  project the score into a field before it and group by or accumulate that field ([#365](https://github.com/kalaspuff/bsonic/pull/365)).
- **A recursive type alias on a model field no longer raises `RecursionError`** ([#433](https://github.com/kalaspuff/bsonic/pull/433), [#431](https://github.com/kalaspuff/bsonic/issues/431)): a
  `PydanticModel` field of `type Tree = int | list[Tree] | None` is stored as pydantic dumps it to
  JSON, and a native model's `Attr[Tree]` is refused with a `TypeError` that names the field and says
  what to declare instead (`Attr[bsonic.JsonValue]`, or a `bsonic.Document` that holds a list of
  itself).
- **A `PydanticModel` whose annotations name a class defined later refuses naive datetimes from its
  first instance**: in such a class (`stop: tuple[datetime, Stop] | None` with `Stop` declared
  below it, often under `from __future__ import annotations`), the fields that named the later
  class took naive datetimes until a repository first used the model, since bsonic declared them
  `AwareDatetime` only then. They are now declared when pydantic completes the class: on its first
  instance, `model_rebuild()`, its JSON schema, or a `TypeAdapter` or FastAPI body that holds it ([#400](https://github.com/kalaspuff/bsonic/pull/400)).
- **A `PydanticModel` that refers to its own model dumps its references as JSON**: `parent:
  bsonic.Ref[Folder] | None` in `Folder` had bsonic build the class again from within its own
  build, until Python's recursion limit, and one of the class's references then had no schema for
  its id: `model_dump_json()` failed with "Unable to serialize unknown type: <class
  'bsonic.ObjectId'>". The build of the reference's schema now reads the class's fields as pydantic
  has resolved them.
- **An update of a part of one member of a union changes only the documents that hold that
  member**: with `payment: Attr[Card | Invoice]` told apart by `kind`, `User.payment.last4.set("1234")`
  (`last4` a field of `Card` alone) on a document whose `payment` is an `Invoice` reported success
  and stored a `last4` key that reads of the `Invoice` ignore. Such an action now comes with a guard
  in the update's filter that the stored `kind` names a member that declares the field: an update
  of one document raises `ValidationError` saying what the document holds and to set the union
  whole, and `update_many()` leaves such documents as they are. Through `each()` or `where()`, the
  array filter takes the elements that hold such a member (`Wallet.payments.each().last4.set("0")`
  changes the cards and leaves the invoices, where it wrote the key into every element). Fields
  that every member declares are changed as before. A union whose member another field chooses
  (`chosen_by=`) is guarded by that field the same way
  ([#446](https://github.com/kalaspuff/bsonic/issues/446)).
- **A union of documents that reads cannot tell apart names both forms of the discriminator**: the
  refusal said only "give documents a discriminator (`field(discriminator=...)`)". It now names a
  `Literal` field that each member declares (`field(discriminator="kind")`, pydantic's
  `Field(discriminator="kind")`) and a function of the stored document
  (`field(discriminator=function)`, pydantic's `Discriminator(function)` with `Tag`ged members); a
  union of other values stored alike (`int | timedelta`) names no discriminator. Where a native
  model's annotation holds pydantic's `Discriminator`, which native models do not read, it says to
  move it to `field(discriminator=...)` or to declare the model a `PydanticModel`
  ([#378](https://github.com/kalaspuff/bsonic/pull/378), [#371](https://github.com/kalaspuff/bsonic/issues/371)).
- **A computed update leaves alone a document without a field it reads**: an expression of `set()`
  reads a field's stored key, so a document stored before a field with a default was declared (or one
  holding it under an old name, `read_names=`) computed with null and stored it: `Late.total.set(Late.price
  + Late.bonus)` stored `total: null` in a float field, and every later read of the document failed.
  `update()` of such a document now raises `ValidationError`, saying to write the field first or give
  the expression a default with `if_null()`, and `update_many()` leaves it as it is ([#443](https://github.com/kalaspuff/bsonic/pull/443)).
- **`unsaved_refs` advises what works in a session's transaction**: the refusal of a write whose
  fetched reference holds unsaved changes said "save it too (in a transaction ...)", but a session's
  transaction (`client.start_session()` + `start_transaction()`, `run_transaction()`) sends each
  write as it is made, and cannot count a save that comes after the one it checks. It now says
  "save it first (in the same transaction when they must change together), or both in
  `client.transaction()` or a batch", which count the writes they hold in any order; the `Client`
  docstring, the configuration reference and the guide say the same
  ([#361](https://github.com/kalaspuff/bsonic/pull/361), [#349](https://github.com/kalaspuff/bsonic/issues/349)).
- **Type checkers take `fetch_refs()` of a frozenset of references, and of an optional set or
  tuple of them**: pyright, mypy and pyrefly refused `bsonic.fetch_refs(items, Shelf.books)` for such
  fields, which run as the others do ([#435](https://github.com/kalaspuff/bsonic/pull/435)).
- **Actions on the keys of a dict keep its `max_length=`**: `Doc.labels["c"].set(3)` (or
  `increment()`, `max()`, `append()`, ... of a key) on a document whose `labels` already held
  `max_length` keys stored one more, past the bound that instances are validated against. Such an action
  now carries a guard in the update's filter that the dict holds the key already or has room for it
  (`$expr` with `$size` of `$objectToArray`): an update by id that it refuses raises
  `ValidationError` (`Doc.labels: would have more keys than max_length=2`), and an update by filter
  leaves the document alone. An action on a key of a dict with `max_length=` that an array holds
  (`Doc.shelves[0].labels["c"]`, `each()`, `where()`) is refused when it is built, as `$expr` cannot
  count that dict, and so is an upsert with such an action (`ValueError`, by id too), as MongoDB
  refuses `$expr` in an upsert's filter: create the document first. An upsert with an `append()` to
  a list of embedded documents with `max_length=`, whose room is counted by `$expr` too and which
  the server failed with that error, is refused the same way. What an upsert inserts from
  actions on a dict's keys, a dict of those keys only, is checked against `max_length=` too, as
  against `min_length=` ([#456](https://github.com/kalaspuff/bsonic/pull/456), [#446](https://github.com/kalaspuff/bsonic/issues/446)).
- **An index's partial filter of a set of values is the same in every process**: `partial_filter=
  Stock.kind.is_in({"a", "b"})` kept the set's order, which changes from one Python process to the
  next, so the index's name and its filter differed between processes, and `ensure_indexes()` in
  another one failed with an `IndexConflictError` (MongoDB's 85, "Index already exists with a
  different name"). `is_in()`, `not_in()`, `contains_any()`, `contains_all()` and `==` of a set now
  sort the set's values, and an index that exists with the values of its `$in` in another order is
  adopted. A `partial_filter={...}` holding a `bsonic.Int64` that fits in 32 bits (which the
  server lists back as an int) no longer differs from the index it created ([#401](https://github.com/kalaspuff/bsonic/pull/401)).
- **`unsaved_refs` counts only a write that stores the referenced instance**: in a
  `client.transaction()` or a batch, any write of the referenced instance counted it as saved, so
  a `delete()` of it let the holder's write through though nothing stored its changes (an
  `update()` of it was refused anyway, as an update of an instance with unsaved changes). Only a
  `create()`, `put()` or `save()` of it counts now. The
  `Client` docstring said the option checks every write of an instance; it checks those that
  store one (`create()`, `put()`, `save()`), and says so, as do the configuration reference and the
  guide: `update()` writes its actions' values, not the instance, and is not checked
  ([#366](https://github.com/kalaspuff/bsonic/pull/366), [#350](https://github.com/kalaspuff/bsonic/issues/350)).
- **An upsert no longer inserts a dict of fewer keys than its `min_length=`**: with `labels =
  field(min_length=2)`, `update(id, Doc.labels["de"].set(1), upsert=True)` (or `increment()`/`max()` of a
  key, or an upsert by a unique key through `update_many()`/`find_one_and_update()`) inserted
  `labels={"de": 1}`; such an upsert is now refused with a `ValueError` before anything is sent ([#444](https://github.com/kalaspuff/bsonic/pull/444)).
- **`timezone=` of a `date` is refused by the date parts and `expr.date_diff()`**: `expr.year()`,
  `month()`, `day()` and the other date parts, and `expr.date_diff()`, took `timezone=` with a `date`
  field (or an expression of one), but bsonic stores a date as midnight UTC, so a time zone west of
  UTC read every date as the day before (`expr.day(Order.day, timezone="America/New_York")` gave 28
  for March 1), and `date_diff()` counted weeks and months across the wrong boundaries. They now raise
  `TypeError` when the expression is built: leave out `timezone=`, whose parts in UTC are the date's
  own, or store a `datetime` to compute in a time zone ([#359](https://github.com/kalaspuff/bsonic/pull/359)).
- **`text_search()` under `|` is refused when the query is built beside a condition that no index
  answers**: MongoDB takes `$text` under `$or` only where an index answers each other condition, and
  refused `bsonic.text_search("cake") | (Cafe.rating * 2 > 9)` when it was sent, whatever the
  indexes. A comparison of two fields or of a computed value (`bsonic.expr`), `!=` of an expression, an
  array's size, and `~` of an `|` of several conditions or of such a comparison, which no index
  answers, now raise `TypeError` when the query is built; the queries guide says which
  conditions an index must answer, which depends on the collection's indexes ([#362](https://github.com/kalaspuff/bsonic/pull/362), [#397](https://github.com/kalaspuff/bsonic/pull/397)).
- **Increments and appends of a field that a document lacks keep its bounds**: a document stored
  before a field with a default was declared has no key for it, and `$inc` stored the amount alone
  (`level = field(default=5, ge=5)`: `increment()` stored 1), `$push` and `$addToSet` only the
  elements added (one element under `min_length=2`). The update's guard now leaves such a document
  out where the amount alone would break a bound (an update of one raises `ValidationError`), and
  lets it through where it would not: `increment()` of an `le=` field on such a document was refused
  before.
- **A write checks a union told apart by a function against what it stores**: with
  `Discriminator(function)`, bsonic stored a member without asking the function how it would read
  the document back, so an instance whose document the function reads as another member (or as
  none) was written, and read back as that member, or not at all. A write of an instance now calls
  the function with the document it is about to store, as a read does (`create()` and `put()` the
  whole document, `save()` where it sets or unsets a path; in repositories, batches and
  transactions), and refuses such an instance with a `ValidationError` that names the field and the
  member it would read back as. So does an update action that stores such a value, when it is built
  (`set()`, `set_on_insert()`, `push()`, `append()`, `prepend()`, `add_to_set()`, `min()`,
  `max()`, and the constants a pipeline `set()` stores: a branch of `expr.cond()`, the default of
  `if_null()`), and so do an upsert's defaults and the stored properties an update computes. Conditions are not checked, so a filter still
  finds the documents stored in a form to repair (`Sheet.body == Sparse()`), and `pull()` removes
  them. Update actions on a part of a member of such a union (`Sheet.body.columns.set(3)`,
  `remove()`, `increment()`, `push()` into it, through lists, dicts and `each()` too) are refused with
  a `TypeError` when they are built, since the function reads the whole document and the change could
  make it read as another member or none: set the member whole, or change the instance and `save()`
  it ([#392](https://github.com/kalaspuff/bsonic/pull/392)). Models without a function discriminator
  do no more work ([#363](https://github.com/kalaspuff/bsonic/pull/363),
  [#382](https://github.com/kalaspuff/bsonic/pull/382), [#353](https://github.com/kalaspuff/bsonic/issues/353), [#364](https://github.com/kalaspuff/bsonic/issues/364)).

### Performance

- **`batch_create()` spends less of the client's CPU**: the creates of models without
  `before_save` hooks are prepared in one pass, without a coroutine for each instance (those with
  hooks as before). 1,000 instances take 6.1 ms of client CPU rather than 6.6 ms, and pydantic
  models 8.0 ms rather than 8.9 ms, building them included (`scripts/benchmark.py`, `--profile dist`
  wheel, MongoDB 9.0) ([#139](https://github.com/kalaspuff/bsonic/issues/139)).
- **Queries and aggregations are quicker to build**: each call of a query's or an aggregation's
  builders (`filter()`, `sort()`, `limit()`, `fetch()`, `match()`, `lookup()`, ...) copied it slot
  by slot through `getattr()`, about 1.9 µs a call with their 21 to 24 slots, and a query walked its
  conditions for `text_search()` and `near()` twice through generators. The copies are now generated
  code (0.35 µs) and the walk is a loop made once: `Model.find(client, condition)` takes 2.0 µs of
  client CPU to build rather than 3.9 µs (0.4.0: 3.2), `.sort()` 1.6 µs rather than 3.2 (0.4.0:
  3.0), and an aggregation of `match()`, `sort()`, `limit()` and `lookup()` 11.4 µs rather than 18.8
  µs (0.4.0: 17.0). `scripts/benchmark_references.py`'s `lookup()` of one house takes 136 µs rather
  than 144 µs (0.4.0: 138).
- **Batches of documents that refer to stored instances no longer look each one up among their
  writes**: since 0.5.0's `unsaved_refs`, each write of a document with a fetched reference asked
  whether the batch or transaction also writes the referenced instance before looking whether it is
  stored, which built a set of the ids of everything the batch writes and looked each document up in
  it. It now asks only where the answer counts (an instance never written, or one with unsaved
  changes under `unsaved_refs`): preparing a `batch_create()` of 1,000 documents that refer to a
  stored instance takes 2.64 µs of client CPU per document rather than 2.76 µs (native models;
  pydantic models 3.81 rather than 3.97, 0.4.0: 2.54 and 3.73). Every refusal stays as it was.

### Documentation

- **What a third agent-usability trial stumbled on with 0.5.0's features**
  ([#368](https://github.com/kalaspuff/bsonic/issues/368)): the usage guide lists the command of
  each section (`bsonic guide usage#4-queries-and-paths`); `bsonic.attr()` of a pydantic class's
  fields goes wherever a path goes (`fetch()` and `through=`, `lookup()`, `group()`, accumulators),
  also through a list (`bsonic.attr(Order.lines).product`); `bsonic.strawberry` and `refs=` take
  `PydanticModel`s, and a reference to a native model gets a resolver over `ref_loader()`; pydantic
  calls a discriminator function with instances too; a FastAPI dependency alias made inside
  `create_app` answers 422 on every route; a value computed after `group()` (`into()`, then
  `project()`), a total of an array's elements (a raw pipeline, until a typed form), and text search
  results ranked in an aggregation; the testing guide keeps `default_database` out of the client's
  options and says which fixture keeps a test in memory; and which `ValidationError` a
  `PydanticModel` raises, and how indexes are named.

## [0.5.0] - 2026-12-09

bsonic 0.5.0 adds what an application needs from MongoDB beyond equality and ranges: text and 2dsphere
indexes declared on models, `text_search()` and geospatial conditions with GeoJSON values
(`bsonic.geo`), and typed aggregation expressions (`bsonic.expr`) for comparing fields, computed
updates and computed projections and groups. The in-memory MongoDB answers the geospatial conditions
on points. The rest is what porting an application with many models showed it needs: instance writes
in a session, `find_one()`, `ref.key`, references loaded through references, reference fields in
GraphQL types, and a check for saves that cascades used to make. The changes that may break a caller
are listed first.

**Upgrading from 0.4.0.** Check these (details below, under "Changes in behaviour"):

- **Instance writes take a client or a session first**
  ([#329](https://github.com/kalaspuff/bsonic/pull/329)): a model's own `delete()`, `save()`,
  `update()` or `refresh()` that overrides the instance method adds `client: bsonic.Client |
  bsonic.Session | None = None, /` before its other parameters (`async def delete(self, client=None,
  /, *, soft=False, **options)`; an `update()` override takes the client as its first positional
  argument, `async def update(self, *args, **options)`) and passes it on, or type checkers refuse the
  override and `await order.save(session)` raises `TypeError` from it; and `put` is a name of the
  model API, which a field cannot take (keep its stored name with `bsonic.StoredName("put")` on a
  field of another name).
- **`ref.id` refuses on targets that keep their `_id` under another name and declare a field named
  `id`** ([#327](https://github.com/kalaspuff/bsonic/pull/327)): read `ref.key` for the stored
  `_id`, or `ref.value.id` for the field once fetched.
- **A codec field that defaults to `None` declares `None` in its type**
  ([#326](https://github.com/kalaspuff/bsonic/pull/326)): `due: Moment = None` (pydantic) or
  `due: Attr[Moment] = field(default=None)` of a type stored by a codec is refused when the class is
  created, and so is a pydantic field of a type bsonic stores as pydantic dumps it or as a secret
  (`website: HttpUrl = None`, `email: EmailStr = None`, `password: SecretStr = None`); write
  `Moment | None` (`HttpUrl | None`).
- **`find_one` is a name of the model API** ([#330](https://github.com/kalaspuff/bsonic/pull/330)):
  a field named `find_one` is refused when the class is created; keep its stored name with
  `bsonic.StoredName("find_one")` on a field of another name.
- **Models that share a collection are ensured together**
  ([#313](https://github.com/kalaspuff/bsonic/pull/313)): `ensure_indexes()`, `plan_indexes()` and
  `verify_indexes()` of models whose indexes conflict (one name with other keys or options, a second
  text index, a unique index that does not start with the collection's shard key) now raise before
  anything is created, where the first model's indexes were created and the others skipped.
- **`to_pydantic()` of a `bsonic.strawberry` type returns the stored instance it came from**
  ([#335](https://github.com/kalaspuff/bsonic/pull/335)): code that used it to copy a stored
  instance (and changed the copy without wanting the original changed) makes the copy itself,
  `instance.model_copy()`.

### Features

- **Text and 2dsphere indexes declared on models, and GeoJSON values**: `bsonic.Index(bsonic.text("title"),
  bsonic.text("body"), weights={"title": 10})` and `bsonic.Index(bsonic.geosphere("place"))` are created,
  compared and planned by `ensure_indexes()`, `plan_indexes()` and `bsonic ensure-indexes` like other
  indexes, with `weights=`, `default_language=` and `language_override=`; what MongoDB would refuse (a
  second text index on a collection, text keys apart, a weight out of range, an unknown language, a
  language field that may hold another value, a 2dsphere key on a field that holds no geometries) is
  refused when the class is created. `bsonic.geo` holds `Point`, `MultiPoint`, `LineString`,
  `MultiLineString`, `Polygon`, `MultiPolygon` and `Geometry`: immutable values checked as they are made
  (ranges, closed rings), stored as GeoJSON objects and read back equal, in models, pydantic models and
  documents without a model. The in-memory MongoDB creates text and 2dsphere indexes and refuses the
  documents a server would refuse for them. Typed conditions search them: `bsonic.text_search("flat white
  -decaf", language=..., case_sensitive=..., diacritic_sensitive=...)` with `sort(bsonic.text_score())` and
  an aggregation's `project(Hit, score=bsonic.text_score())`, and `near(point, min_distance=, max_distance=)`,
  `within(polygon)`, `within_distance(point, meters)` and `intersects(geometry)` on `bsonic.geo` fields; what
  MongoDB refuses (two text searches, a text search under `~` or with `hint()`, `near()` under `|`, in a
  `count()` or an aggregation, ...) is refused when the query is built. The in-memory MongoDB answers
  `within()`, `within_distance()` and `intersects()` on fields of points as a server does (great-circle
  edges, held to MongoDB 7.0 and 8.0 by differential tests; a polygon the server refuses, such as a ring that
  crosses itself, fails with the server's error), and refuses text search and `near()` by name
  ([queries guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/queries.md#text-search-and-places),
  [modeling guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/modeling.md#text-and-geospatial-indexes),
  [ADR 0048](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0048-text-and-geospatial-indexes-on-models.md),
  [#303](https://github.com/kalaspuff/bsonic/pull/303), [#304](https://github.com/kalaspuff/bsonic/pull/304), [#305](https://github.com/kalaspuff/bsonic/pull/305); [#146](https://github.com/kalaspuff/bsonic/issues/146)).
- **Typed aggregation expressions** ([ADR 0049](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0049-typed-aggregation-expressions.md)):
  arithmetic of paths builds a `bsonic.Expression[T]` (`Order.price * Order.qty` is an
  `Expression[float]`), `path.if_null(default)` is `$ifNull`, and `bsonic.expr` holds `cond()`,
  date parts and date arithmetic, string and number functions, `mod()`, `size()` and `now()`.
  pyright, mypy and pyrefly follow the value types (numbers stay numbers, `str + int` is refused,
  a nullable operand makes a nullable result), every constant is a `$literal`, and
  `expression.to_expression()` gives the compiled form. See [Queries and updates](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/queries.md#expressions).
- **Comparisons of fields** ([ADR 0050](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0050-comparisons-of-fields-as-expr-conditions.md)):
  a comparison of a path or an expression with another (`Order.shipped_at > Order.paid_at`,
  `Order.price * Order.qty > 100`) is a `$expr` condition for `find()`, `count()`, `update_many()`,
  `delete_many()`, `update(condition=...)` and `Aggregation.match()`, with the meaning of a filter:
  a null or missing side matches no `<`, `<=`, `>` or `>=`, and `==`/`!=` treat null and missing
  alike. bsonic refuses `$expr` where MongoDB does (`elem_match()`, `pull()`, `where()`, partial
  index filters, upserts) before anything is sent. See [Comparing fields](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/queries.md#comparing-fields).
- **Computed updates** ([ADR 0051](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0051-pipeline-updates-of-computed-values.md)):
  `path.set(expression)` (`Order.total.set(Order.price * Order.qty)`) has MongoDB compute the
  value from the document, in a pipeline update, through every write that takes update actions
  (repositories, models, instances, queries, batches and transactions). The field's type must hold
  the values (type checkers and bsonic refuse a float into an `int` field, or a value that may be
  `None` into a required one), and its bounds become guards. The in-memory MongoDB runs
  pipeline-style updates. See [Computed updates](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/queries.md#computed-updates).
- **Expressions in aggregations** ([ADR 0052](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0052-expressions-in-aggregation-stages.md)):
  `project(Model, field=expression)`, `group(expression)` and the accumulators
  (`bsonic.sum(Order.price * Order.qty)`) take typed expressions; a projected field's type must hold
  the expression's values. See [Computed values](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/aggregation.md#computed-values).
- **Instance writes in a session**: `await order.save(session)`, `put(session)` (new on instances),
  `update(session, ...)`, `delete(session)` and `refresh(session)` take a client or a session first,
  as the classmethods do, and write through `session.model(Order)`: in the session and its
  transaction, binding the instance to it. Without it, an instance read outside a transaction wrote
  outside it, with no error ([#329](https://github.com/kalaspuff/bsonic/pull/329)).
- **`Model.find_one(client, *conditions)`** and `client.model(Model).find_one(*conditions)`: the
  first document that meets the conditions, or `None`, in one call, as `find(...).first()` (and on
  `PydanticModel`), through the repository's `find()`
  ([#330](https://github.com/kalaspuff/bsonic/pull/330)).
- **`ref.key`**: the stored `_id` of the document a `bsonic.Ref` refers to, whatever its model names
  its id field; code that handles references to any model reads it
  ([#327](https://github.com/kalaspuff/bsonic/pull/327)).
- **`bsonic.is_stored_validation(info)`**: tells a pydantic validator whether bsonic validates its own
  values (a read of a validated model, or the revalidation of an instance before a write) rather
  than input (construction, `model_validate()`, an assignment). A validator that derives a value
  from referenced documents, which reads and writes do not fetch, computes it only when this is
  `False` ([pydantic guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/pydantic.md#validators-that-read-referenced-documents),
  [#328](https://github.com/kalaspuff/bsonic/pull/328)).
- **References of references** ([#333](https://github.com/kalaspuff/bsonic/pull/333)):
  `Query.fetch(Order.customer, through=(Customer.region,))` and `bsonic.fetch_refs(orders,
  Order.customer, through=(Customer.region,))` go on through the documents they load, level by
  level, with one `find` per model and level (never a `$lookup`); `order.customer.value.region.value`
  is then the `Region`, typed. A path of a model that no level loads, and paths that lead back to
  their own model, are refused when the query is built. See [References loaded with the read](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/repositories.md#references-loaded-with-the-read).
- **Reference fields as GraphQL object types** ([#334](https://github.com/kalaspuff/bsonic/pull/334)):
  `bsonic.strawberry.type(model=Order, refs={"customer": CustomerType})` makes `customer:
  strawberry.auto` of a `Ref[Customer]` the `CustomerType` (and a list of references a list of
  them), resolved through the request's `ref_loader()`, which the field makes when first needed and
  keeps in the request's context: one query per model for every reference a request asks for, and
  none for references `fetch()` loaded. Without `refs=`, a reference stays its `ID`. See [With
  references](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/web-applications.md#with-references).
- **A check for changes of fetched references left unsaved** ([#336](https://github.com/kalaspuff/bsonic/pull/336)):
  `bsonic.Client(..., unsaved_refs="raise")` refuses a write of an instance that holds a fetched
  reference whose instance has unsaved changes (`bsonic.changed(ref.value)`), with a
  `ValidationError` that names the field; `"warn"` gives a `bsonic.UnsavedRefWarning` and writes.
  It finds the saves that an ODM which saved references in cascade made; off by default, at no
  cost. See [Moving from another ODM](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/moving-from-another-odm.md#cascading-saves-become-explicit-saves-and-saving-the-holder-loses-the-changes-of-what-it-refers-to).
- **Unions of embedded models told apart by a function** ([#325](https://github.com/kalaspuff/bsonic/issues/325)):
  a pydantic field `Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")],
  Discriminator(shape)]` was refused when the class was created; bsonic now calls the function
  with each stored document as a dict and reads the member whose tag it returns, storing nothing
  more. See [Pydantic models](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/pydantic.md).

### Changes in behaviour

- **A model's override of an instance write keeps the client first, and `put` is reserved**: since
  instance writes take a client or a session as their first argument, an override of `delete()`,
  `save()`, `update()` or `refresh()` written without it no longer type-checks as an override (and a
  call with a session raises `TypeError` from it), and a field named `put` is refused when the class
  is created, as other names of the model API are
  ([#329](https://github.com/kalaspuff/bsonic/pull/329)).
- **A codec field whose default is `None` must allow `None`**: a field stored by a codec (its own,
  or its type's) whose default was `None` while its type did not allow `None` was accepted when the
  codec's `validate()` or the type's pydantic schema took `None`, and a write then handed `None` to
  the codec's `encode()`, which failed with whatever it raised (`'NoneType' object has no attribute
  ...`), far from the declaration; a pydantic field of a type bsonic stores as pydantic dumps it
  (`website: HttpUrl = None`, `EmailStr`, `SecretStr`) failed the same way (`expected str, got
  NoneType`). Such a class is now refused when it is created, with a message that says to declare
  `X | None`, which stores `None` as `null`
  ([#326](https://github.com/kalaspuff/bsonic/pull/326)).
- **`ref.id` on a target with a field named `id` raises `AttributeError`**: a model that keeps its
  `_id` in a field of another name (`pk: Attr[ObjectId] = bsonic.id_field(...)`) and declares a field
  named `id` (the id its API shows) gave its `_id` as `ref.id` of a reference to it, so code that read
  it as the application's id ran on with the wrong value. It now raises `AttributeError` naming
  `ref.key` (the stored `_id`) and `ref.value.id` (the field, once fetched); other targets keep
  `ref.id` ([#327](https://github.com/kalaspuff/bsonic/pull/327)).
- **`find_one` is reserved**: a field named `find_one` is refused when the class is created, as
  other names of the model API are ([#330](https://github.com/kalaspuff/bsonic/pull/330)).
- **`to_pydantic()` of an object made by `from_pydantic()` of a stored instance returns that
  instance** ([#335](https://github.com/kalaspuff/bsonic/pull/335)), with the object's values
  that differ validated together with the instance's others, as the model validates a new instance
  (a refused value changes nothing), and stored in it, so a mutation that edits a `bsonic.strawberry`
  object type and saves the model behind it updates its document, and writes the changed fields
  alone; before, it made a new instance, whose
  `save()` wrote another document. An instance never stored still gives a new one. See [GraphQL
  with Strawberry](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/web-applications.md#with-references).
- **`instance.update()` takes `None` first, and refuses what is not an action**: `save()`, `put()`,
  `delete()` and `refresh()` take `None` as no client, but `update(None, ...)` raised
  `AttributeError`, and so did a session given after the actions (`update(Order.qty.set(2), session)`)
  or any other value among them, there and in a repository's `update()`, `update_many()` and
  `find_one_and_update()`, a query's `update()` and a batch's or transaction's `update()`.
  `update(None, *actions)` is now `update(*actions)`, for type checkers too, and anything among the
  actions that is neither an update action nor a `raw_pipeline()` raises `TypeError` before any I/O,
  saying that the client or session goes first. Called on the class (`Order.update(client, ...)`,
  `Order.save(client)`), the instance writes raise `TypeError` naming the instance call, not a
  `RuntimeError` about an unbound `Client` instance
  ([#346](https://github.com/kalaspuff/bsonic/pull/346)).

### Documentation

- **The guide for moving from another ODM** gains a recipe for filter layers that edit dict filters
  (a list of conditions combined at the end, sort names through an allowlist, cache keys from the
  `repr()` of the list), the minimum releases of pydantic (2.11) and Strawberry (0.345) in its first step, and
  `count()` of a paged query among the traps
  ([#331](https://github.com/kalaspuff/bsonic/pull/331)).

### Bug fixes

- **`push()` and `add_to_set()` of a nullable field are refused into a list of non-null values**:
  `group()` took a path's `$push` to add nothing where the field is `None`, but a field that may be
  `None` stores it as null, which `$push` and `$addToSet` add, so `into()` accepted a result model
  whose `list[str]` field then failed the read with `DocumentDecodeError`. `into()` now raises the
  `TypeError` that a `push()` of an expression that may be `None` gets: declare the elements as
  `str | None`, or give the value a default with `if_null()` ([#344](https://github.com/kalaspuff/bsonic/pull/344)).
- **`ensure_indexes()`, `plan_indexes()` and `verify_indexes()` take every model of a collection**:
  given two unrelated models stored in one collection, they skipped the second, whose indexes were
  neither created nor reported. The indexes of all of them are now ensured together: an index both
  declare alike is one index, and one name declared with other keys or options, a second text index, a
  second shard key, a unique index that does not start with the shard key, or a field of another model at the text index's language override that may hold no language is
  refused before anything is created ([#313](https://github.com/kalaspuff/bsonic/pull/313)).
- **A write of an instance that refers to itself**: with `Client(unsaved_refs="raise"|"warn")`, an
  instance whose reference (in a field, a list of references or an embedded document) held the
  instance itself had its own unsaved changes reported, so its `save()` or `put()` was refused (or
  warned of), though that write is the one that stores them; and whatever the option, a `create()`
  or `put()` of a new instance that referred to itself was refused as referring to an instance never
  written. The instance being written now counts as written and saved for its own references ([#342](https://github.com/kalaspuff/bsonic/pull/342)).
- **A union's discriminator given as `Field(discriminator=Discriminator(...))` inside a list, a dict, a
  tuple or `| None` picks the member, as at the top level of a field**: in an inner `Annotated`
  (`list[Annotated[Annotated[Grid, Tag("grid")] | Annotated[Rows, Tag("rows")],
  Field(discriminator=Discriminator(shape))]]`), the `Discriminator` that pydantic's `Field` holds was
  not unwrapped, so the class was refused with an error that asked for the discriminator it had been
  given; `Field(discriminator=Discriminator("kind"))` there was skipped alike. The function or the
  field it names is now used, as for a bare `Discriminator(...)`, and documents round-trip through a
  write and a read
  ([#355](https://github.com/kalaspuff/bsonic/pull/355)).

## [0.4.0] - 2026-12-08

bsonic 0.4.0 bounds what a delete rule may delete (`max_cascade=`, 10,000 documents by default), lets
the hooks of the client attach to a mixin, adds `bsonic ensure-indexes` as the deployment step of
indexes and `get_or_raise()` on the model class, and refuses calls that would have skipped delete
rules or compared references by a collation. Validated reads of pydantic models cost less CPU, large
cascades and the in-memory MongoDB's lookups by id are much faster, and the 0.3.0 correctness review's
fixes (codecs, unique indexes, GridFS, `join()`, delete rules without a transaction) are in.

**Upgrading from 0.3.0.** Check these (details below, under "Changes in behaviour"):

- **Deletes are bounded** ([#298](https://github.com/kalaspuff/bsonic/pull/298)): a delete whose
  cascades would delete more than 10,000 documents, at every level together, now raises
  `ReferencedError` and deletes nothing, unless it says `max_cascade=` with a larger bound, or
  `None` for none. A model's own `delete()` that overrides the instance method with its overloads
  adds `max_cascade: int | None = 10_000` to them (an override that passes `**options` on to
  `super().delete()` needs nothing).
- **A model that shares its collection with another model that delete rules refer to** refuses
  deletes: a delete through a model of a collection that another, unrelated model's rules refer to
  raises `TypeError` before anything is written (the rules are keyed by class and would not apply),
  unless it says `rules=False`, and a cascade into such a collection is refused the same way
  ([#282](https://github.com/kalaspuff/bsonic/pull/282)). Delete through the model the rules refer
  to instead.
- **`join()` with a collation**: `Query.join(path, *conditions)` combined with a `collation()` other
  than `simple` raises `ValueError` when the target's ids may be text (`str` ids, codec or `Any`
  ids, document ids); `$lookup` would compare them by the collation. Read the target's ids with the
  collation first and filter by them ([#280](https://github.com/kalaspuff/bsonic/pull/280)).
- **A `strawberry.auto` field of a `Literal`** (or of a PEP 695 alias of one) raises `TypeError` where
  the class is declared, with what to write instead (declare `str`, or an `enum.Enum`); Strawberry
  failed with "Unexpected type" when the schema was built
  ([#289](https://github.com/kalaspuff/bsonic/pull/289)).
- **A codec's `decode()` that raises** any exception but `MemoryError` (a `KeyError` of a missing
  key, say) now makes the read raise `DocumentDecodeError` (a `ValidationError`, which
  `on_decode_error()` covers) where it raised the exception itself
  ([#272](https://github.com/kalaspuff/bsonic/pull/272)).
- **GridFS**: a download of a file whose last chunk is stored twice raises `GridFSCorruptFileError`
  where it returned one of the two at random ([#275](https://github.com/kalaspuff/bsonic/pull/275)).
- **Indexes**: `unique=True` on an optional or array field of a codec type or `Any` declares a
  partial index now, so `ensure_indexes()` creates it next to the old one (named
  `tag_1_xxxxxxxx`) on an existing deployment, and the old `tag_1` is left for you to drop
  ([#273](https://github.com/kalaspuff/bsonic/pull/273)).
- **`Query.exists()` with `skip(n)`** says whether a document follows the skipped ones; it ignored the
  skip ([#278](https://github.com/kalaspuff/bsonic/pull/278)).

### Features

- **A hook of the client may be a mixin's**: `client.hook(point, Auditable)` takes any class and runs
  for every model that inherits it, as dynamoxy's hooks do, also on what the repository of a
  polymorphic base reads and writes of its subclasses that inherit it. A class that no model can
  inherit (`bool`, a final class that is no model) or that `issubclass()` cannot test (a protocol
  that is not `runtime_checkable`) is refused when the hook is registered
  ([#291](https://github.com/kalaspuff/bsonic/pull/291),
  [#251](https://github.com/kalaspuff/bsonic/issues/251)).
- **`bsonic ensure-indexes`, the deployment step of indexes in one line**:
  `bsonic ensure-indexes myapp.models` (or `python -m bsonic ensure-indexes`) imports the modules
  (`bsonic.import_models()`) and creates the indexes their models declare; `--plan` prints what it
  would do, `--verify` checks them (`--strict`: every one), and `--modify` changes a TTL in place.
  It takes the connection string from `--uri` or `MONGODB_URI`, never prints its password, and exits
  0 when in sync, 1 when something differs and 2 when it cannot run. The deployment guide shows it,
  and the start-up check that catches `(MissingIndexError, IndexConflictError)`
  ([#293](https://github.com/kalaspuff/bsonic/pull/293),
  [#252](https://github.com/kalaspuff/bsonic/issues/252)).
- **Cascades are bounded in volume**: every delete takes `max_cascade=`, the most documents its
  cascades may delete at every level together, 10,000 by default (`None`: no bound). A delete whose
  cascades would delete more raises `ReferencedError`, naming the rule whose cascade reached the
  bound, and deletes nothing: without a transaction (`atomic=False`) or in a transaction of the
  application's it is refused before any write, and in the transaction bsonic opens the refusal
  aborts it. A rule declared by mistake, or a delete of the wrong document, can no longer empty a
  collection ([ADR 0046](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0046-a-bound-on-the-documents-a-cascade-deletes.md),
  [#298](https://github.com/kalaspuff/bsonic/pull/298),
  [#253](https://github.com/kalaspuff/bsonic/issues/253)).
- **`get_or_raise()` on the model class**: `await Document.get_or_raise(client, id)` beside `get()`
  (`PydanticModel` too), as `client.model(Document).get_or_raise(id)` does; it raised
  `AttributeError` before ([#286](https://github.com/kalaspuff/bsonic/pull/286),
  [#284](https://github.com/kalaspuff/bsonic/issues/284)).

### Changes in behaviour

- **A delete cannot skip the rules of a shared collection**: with `Ref[Author]` rules keyed by
  class, a second, unrelated model of the same collection (`class AuthorName(bsonic.Model,
  collection="authors")`) deleted the same documents with no rules applied, leaving the books of an
  author it deleted. Its deletes (and a cascade that reaches the collection through it) now raise
  `TypeError`, naming the other model and its rules, before anything is written; `rules=False`
  deletes as before ([#282](https://github.com/kalaspuff/bsonic/pull/282),
  [#268](https://github.com/kalaspuff/bsonic/issues/268)).
- **`join()` conditions refuse a collation on targets whose ids may be text**: `$lookup` compares
  references with their targets' `_id`s by the aggregate's collation, so with a case-insensitive
  collation a dangling `Ref(Slug, "abc")` met the document `"ABC"`, and the query returned a
  document whose reference then loaded `None`. The query now raises `ValueError` when it is built,
  in either call order, saying to find the target's ids with the collation first
  ([#280](https://github.com/kalaspuff/bsonic/pull/280),
  [#267](https://github.com/kalaspuff/bsonic/issues/267)).
- **A codec's `decode()` may raise anything**: any `Exception` but `MemoryError` that `decode()`
  raises on a stored value (the `KeyError` of a document without `cents`, as the codecs docstring's
  own example does) is a document that does not fit: `DocumentDecodeError` names the field, the
  codec and the exception (`total: Money cannot read the stored value: KeyError: 'cents'`), and
  `on_decode_error("skip")` skips it. It aborted the read with the bare exception before
  ([#272](https://github.com/kalaspuff/bsonic/pull/272),
  [#266](https://github.com/kalaspuff/bsonic/issues/266)).
- **`register_codec()` again with a new instance of the same codec is a no-op**: a module imported
  twice, or `importlib.reload()`, makes a new codec instance (and class), which raised "has a codec
  registered already". It is a no-op when the codec equals the registered one or is an instance of
  a class of the same module and qualified name with the same attributes; another codec for the
  class is still refused ([#274](https://github.com/kalaspuff/bsonic/pull/274),
  [#269](https://github.com/kalaspuff/bsonic/issues/269)).
- **Unique optional fields of codec types and `Any` let any number of documents lack a value**:
  `unique=True` on an optional or array field whose values a codec stores (except
  `EpochMillisCodec`), or on an `Any` field, allowed only one document without a value, though the
  modeling guide promises any number. The index now has a partial filter on every BSON type but
  null, and equalities on the field add the same `$type` so that the planner keeps using the index.
  The index definition changes: `ensure_indexes()` creates the new index (named
  `tag_1_xxxxxxxx`) next to the old `tag_1`, which is left to drop
  ([#273](https://github.com/kalaspuff/bsonic/pull/273),
  [#265](https://github.com/kalaspuff/bsonic/issues/265)).
- **`exists()` follows `skip()`**: `query.skip(n).exists()` said `True` whenever any document
  matched, while `count()` applied the skip; it now says whether more than `n` documents match
  ([#278](https://github.com/kalaspuff/bsonic/pull/278),
  [#267](https://github.com/kalaspuff/bsonic/issues/267)).
- **A GridFS download refuses a last chunk stored twice**: in a bucket without the unique chunks
  index (which buckets made by other tools may lack) one of two chunks with the last `n` was
  returned at random; the download raises `GridFSCorruptFileError` ("chunk N of M is stored
  twice"), as it did for a duplicate in the middle. A cancelled `write()` of an upload stays
  partial: `upload.length` counts the bytes it took, and the guide says how to go on from there
  ([#275](https://github.com/kalaspuff/bsonic/pull/275),
  [#270](https://github.com/kalaspuff/bsonic/issues/270)).
- **`first()` and `one()` of a `fetch()` query read the targets as `all()` does when they are
  large**: the one `$lookup` aggregate that reads a document with its targets failed on a server
  with `BSONObjectTooLarge` (10334) when the targets took more than 16 MiB. When the server refuses
  it, they now read the documents and then their targets; small documents keep the single
  aggregate, and inside a transaction they always take the two reads
  ([#276](https://github.com/kalaspuff/bsonic/pull/276),
  [#267](https://github.com/kalaspuff/bsonic/issues/267)).
- **A `strawberry.auto` field of a `Literal` is refused at the class statement**: GraphQL has no
  `Literal`, and Strawberry's own error when the schema is built names only the type; `type()` and
  `input()` raise `TypeError` where the class is declared, saying to declare `str` (or `int`,
  `bool`, as the values are) or to make the model's field an `enum.Enum`
  ([#289](https://github.com/kalaspuff/bsonic/pull/289),
  [#224](https://github.com/kalaspuff/bsonic/issues/224)).
- **The `TypeError`s of calls by analogy name the call to make**: `Model.delete(client, id)` and
  `client.model(Model).create(field=value)` raised `TypeError` before too (Python's "takes 1
  positional argument", "unexpected keyword argument"); the messages now name
  `await client.model(Model).delete(id)` and `await instance.delete()`, and say that `create()`
  takes an instance and `Model.create(client, **values)` takes field values. An instance's
  `delete()` is unchanged, and so is overriding it
  ([#286](https://github.com/kalaspuff/bsonic/pull/286),
  [#284](https://github.com/kalaspuff/bsonic/issues/284)).

### Bug fixes

- **A delete with `atomic=False` applies the rules of the documents it deleted only**: a cascade
  without a transaction reads the ids it will delete and deletes those that still refer to what is
  deleted; a document that stopped referring in between was kept, but the nullify, pull and cascade
  writes of the level below were still applied to what referred to it. Each planned write now
  remembers the documents it applies to and sends the writes of a document that a cascade kept only
  when another cascade deletes it, at every level
  ([#283](https://github.com/kalaspuff/bsonic/pull/283),
  [#268](https://github.com/kalaspuff/bsonic/issues/268)).
- **A delete by filter whose outcome is unknown says its rules were not applied**: when the delete
  of `delete_many(atomic=False)` or `find_one_and_delete(atomic=False)` raised
  `WriteOutcomeUnknownError`, was cancelled once sent, or raised `WriteConcernError`, the documents
  may have been deleted while their cascade, nullify and pull rules never were written, and the
  error said nothing. It now carries a note saying so, and that a delete again with the same filter
  finds what is left ([#281](https://github.com/kalaspuff/bsonic/pull/281),
  [#268](https://github.com/kalaspuff/bsonic/issues/268)).
- **A delete with rules, or a `client.transaction()`, cancelled while its commit runs is settled
  after the commit**: the instances remembered their writes as of unknown outcome but not as
  cancelled, so their next write could read the document to settle it before the core had
  finished the commit, which goes on without its caller
  ([#295](https://github.com/kalaspuff/bsonic/pull/295),
  [#253](https://github.com/kalaspuff/bsonic/issues/253)).
- **A model class that bsonic refused is no model of its base's hierarchy**: a subclass refused when
  it was defined (one that changes its base's delete rule, say) stayed among its base's subclasses
  while something held it, such as the traceback of its error, and building the base's repository,
  which a cascade does, raised the refusal again; it is now left out
  ([#299](https://github.com/kalaspuff/bsonic/pull/299),
  [#292](https://github.com/kalaspuff/bsonic/issues/292)).
- **A `Decimal` id written with another exponent loads the document it matches**: MongoDB compares
  `Decimal128` values as numbers, so `Ref(Price, Decimal("1.5"))` met the document with `_id`
  `Decimal("1.50")`, but `fetch()`, `join()`, `fetch_refs()` and `batch_get()` keyed the found
  documents by the encoded value and loaded `None` or left it out; they key by the normalized value
  now ([#277](https://github.com/kalaspuff/bsonic/pull/277),
  [#267](https://github.com/kalaspuff/bsonic/issues/267)).
- **The hooks of a client keep no model class alive**: the classes whose hooks a client looked up
  stayed alive as long as the client did; a model class made in a function (a test's, a plugin's)
  is now collected once nothing else holds it
  ([#294](https://github.com/kalaspuff/bsonic/pull/294)).
- **A GridFS upload whose abort fails says what it left**: the note on the error names the chunks
  collection and the files id they keep (the id itself when bsonic made it), and how to delete
  them: `bucket.delete(id)`, or a delete of the chunks by `files_id`
  ([#294](https://github.com/kalaspuff/bsonic/pull/294),
  [#254](https://github.com/kalaspuff/bsonic/issues/254)).

### Performance

- **The in-memory MongoDB reads through indexes**: a query, update, delete, count, `distinct` or
  aggregate whose filter has an equality or a `$in` on `_id` or on the first field of an index reads
  only the documents the index holds with those values, and a `$in` matches through its values
  sorted, rather than comparing each value with every one of its list. A `$in` of 1,000 `_id`s on a
  collection of 100,000 documents takes 1.3 to 5.2 ms to find, update or delete rather than 850 to
  860 ms (19 to 22 ms by a field without an index), and an `atomic=False` delete whose rules cascade
  to 50,000 documents 0.16 s rather than 10.3 s (`scripts/benchmark_memory.py`, the build `uv run`
  makes; in a transaction, the default, the cascade took 0.1 s already); the answers stay
  MongoDB's, held to 7.0 and 8.0 by the differential tests
  ([ADR 0047](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0047-in-memory-queries-read-through-indexes.md),
  [#300](https://github.com/kalaspuff/bsonic/pull/300),
  [#297](https://github.com/kalaspuff/bsonic/issues/297)).
- **Validated reads of pydantic models leave out the check of input keys**: a `bsonic.PydanticModel`
  that pydantic validates on reads (`validate_reads=True`, or a model with validators) validates
  them with a validator of its own, without the check that refuses `_id` and the fields bsonic sets
  as input, which pydantic ran for every document since 0.3.0. Reading 10,000 documents takes
  42.2 ms of client CPU rather than 49.3 ms, and 100,000 take 499 ms rather than 764 ms; the
  constructor, `model_validate()`, nested models and request bodies refuse those keys as before
  (pydantic 2.13 and later; [#290](https://github.com/kalaspuff/bsonic/pull/290),
  [#244](https://github.com/kalaspuff/bsonic/issues/244)).
- **The `"deny"` checks of a large cascade scale with it**: checked before anything is sent
  (`atomic=False`, or in a transaction of the application's), each check left out what the delete
  deletes itself with a `$nin` of every one of those ids, for every thousand ids of every rule and
  level, so its filters grew with the square of the cascade. Past a thousand ids, a check now reads
  the ids of the documents that refer until one is not among them. An `atomic=False` delete whose
  cascade deletes 50,000 documents that a `"deny"` field refers among sends 2.5 MB of filters
  rather than 49 MB, and takes 1.2 s rather than 3.9 s on a local MongoDB 9.0
  ([#296](https://github.com/kalaspuff/bsonic/pull/296),
  [#253](https://github.com/kalaspuff/bsonic/issues/253)).

### Documentation

- The guides say that what a delete rule deletes or changes, and every write by id or filter, runs
  no hooks (the usage, repositories and migration guides, the skill and `llms.txt`), show an
  audit-log recipe on `client.hook()`, delete a folder's attachments and their GridFS files
  correctly, and show codecs that pass pyright's strict mode; the usage guide has a table of what
  is on the class, a repository and an instance, and says how to override `delete()`
  ([#285](https://github.com/kalaspuff/bsonic/pull/285),
  [#286](https://github.com/kalaspuff/bsonic/pull/286),
  [#284](https://github.com/kalaspuff/bsonic/issues/284)).

### Tests

- The tests that bound a time written by the client (an `ObjectId`'s, GridFS's `uploadDate`,
  `created_at`) allow a second on either side, for clocks that disagree by their granularity, as
  Windows' do ([#288](https://github.com/kalaspuff/bsonic/pull/288),
  [#205](https://github.com/kalaspuff/bsonic/issues/205)).

## [0.3.0] - 2026-12-08

bsonic 0.3.0 loads references with the read and filters through them, applies delete rules that
references declare, stores files in GridFS buckets, takes a codec once per type, and adds the
hooks of the client, a repository class per model, `bsonic.schema_of()`, Strawberry GraphQL types
and binary fields of any subtype. It ships its guides in the package (`bsonic guide --list`), and
costs less client CPU per command. Property, malformed-input, failover and soak tests now check
what the earlier releases promised, and found the bugs fixed below.

**Upgrading from 0.2.0.** Nothing in the API was removed or renamed. Check these (details below,
under "Changes in behaviour" and "Bug fixes"): a `PydanticModel` refuses a naive datetime where it
is given (it was refused when written), and a value for `created_at`, `updated_at` or `version` in
`model_validate()` or the constructor (assign it on the instance instead); every `after_*` hook runs when one of them
raises (the ones after it were skipped); a document over 16 MiB raises `DocumentTooLargeError`, a
`ValidationError`, where it raised `WriteError` or `CommandError` for some writes;
`PydanticModel.model_validate({"_id": ...})` raises rather than ignore the key; a write of a model
that holds a `Ref` to an instance never written is refused; a `float` field refuses an `int` a
double cannot hold exactly, and an `Enum` field a value of another type than its members'; and
`after()` raises `InvalidCursorError`, still a `ValueError`; `is_in()`, `not_in()`,
`contains_any()`, `contains_all()`, `discard()` and `==` of a set refuse a value that its codec
stores as a regular expression (`ValidationError`; compare such values one at a time); a document with a string that is not
valid UTF-8 fails its own read with `DocumentDecodeError` (a `ValidationError`, which
`on_decode_error()` covers) where the read raised `InvalidResponseError`.

### Features

- **Hooks of the client**: `@client.hook("after_save", User)` registers a lifecycle hook for a
  model and its subclasses, and `@client.hook("after_delete")` one for every model, without
  touching the model classes: for auditing, cache eviction, outbox writes and metrics per model.
  The points are those of the model decorators; a hook is a function of the instance and a
  `bsonic.HookContext` (`operation`, `model`, `client`, `session`), sync or async (`after_load`
  sync). Hooks of the client run after the model's own, at the same points: the writes of
  instances (`create`, `put`, `save`, `update`, `delete`, batches, transactions) and every
  instance a read builds or refills; writes by id or filter run none, and a `before_*` hook that
  raises aborts the write. Every repository of the client runs them (`session.model()`,
  `with_options()`, `bsonic.use()`), and no other client. `client.hook(point, User, hook)` (or `model=User`, as in
  dynamoxy) returns a function that removes it, and `without_hooks()` skips them with the model's,
  by the function's name or `name=`; a function that cannot take `(instance, context)` is refused
  when it is registered ([#124](https://github.com/kalaspuff/bsonic/issues/124)).

- **References loaded with the read, and filters through them**: `Query.fetch(*paths)` loads the
  references at the paths with the query that reads them (`House.find(client).fetch(House.owner,
  House.tags).all()`), so that `house.owner.value` is the `Owner`, typed, without another await
  (`None` for a deleted owner). Paths may be inside embedded documents and lists of them. Each
  batch's references are read with one `$in` per target model, and `first()` and `one()` read the
  document and its references with one `aggregate`; order, pages and cursors, projections and
  every other setting work as before. `Query.join(path, *conditions)` keeps the documents whose
  references point to a document that meets typed conditions on the target model
  (`House.find(client).join(House.owner, Owner.name == "Ann")`): one `aggregate` with a `$lookup`
  and an `$elemMatch`, returning typed instances with those references loaded; order, `skip()`,
  `limit()`, pages, `count()`, `exists()` and `ids()` follow its conditions, and an order by the
  target's fields, `distinct()`, `explain()`, `update()` and `delete()` refuse them. `House.owner.name`
  now says how to filter or load through the reference. `bsonic.fetch_refs()` takes paths inside
  embedded documents, and reads with about a quarter less client CPU (each id is encoded once).
  `scripts/benchmark_references.py` measures the ways
  ([ADR 0042](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0042-references-loaded-with-the-read.md),
  [#150](https://github.com/kalaspuff/bsonic/issues/150)).

- **Codecs declared once per type**: a class of the application's own declares its codec on
  itself (`__bsonic_codec__: ClassVar[bsonic.Codec[Millis]]`, assigned a `MillisCodec()`), and a
  class it does not own is registered once with `bsonic.register_codec(cls, codec)`, as the
  application starts. Every field of the type then uses the codec without `field(codec=)`, at any
  depth (lists, tuples, sets, dicts, embedded documents, unions of documents, `| None`) and in
  native and pydantic models alike (before pydantic's JSON form), and a field's own codec still
  wins; typed conditions and update actions encode their values through it; and documents without
  a model (`client.collection(...)`'s writes, filters and updates, `bsonic.raw_filter()`,
  `bsonic.raw_update()`, pipeline stages, `bsonic.F(...)`, `Any` values) encode instances of the
  type with it, where they raised `InvalidDocumentError` before. Reads of plain documents give
  back what is stored. What a codec returns is a value: a key in it that starts with `$`, holds a
  `.` or is empty is refused, even inside a filter whose own keys are operators. A registration
  after a model class that already stores the type in another way (a pydantic field stored as
  pydantic dumps it) is refused, naming the fields; so are a second codec for a class, and a codec
  for a class that bsonic stores itself (`str` and its subclasses, enums, documents, ...). A native
  model's refusal of a field of a class without a codec now names both ways to give it one.
  Values of other types, and models without such fields, encode and decode as before
  ([ADR 0040](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0040-codecs-declared-once-per-type.md),
  [#185](https://github.com/kalaspuff/bsonic/issues/185)).

- **GridFS buckets**: `client.gridfs("avatars")` (the default database) and
  `client.database("media").gridfs()` store files of any size as every driver's GridFS does, so
  that PyMongo reads what bsonic stores and the other way round. `await bucket.upload(name, data,
  metadata=...)` takes bytes, a file opened in binary mode or an iterable of bytes (asynchronous or
  not) and returns the id; `open_upload()` takes the bytes in pieces; `async for chunk in
  bucket.download(id)` streams a file (or the bytes `start` to `end` of it), `read()` returns it,
  and `download_by_name()`/`read_by_name()` read a revision; `get()` and `find()` return
  `bsonic.GridFSFile` records, and `delete()`, `rename()`, their `_by_name` forms and `drop()`
  change them. Uploads and downloads stream in the Rust core, about 8 MiB of chunks per command:
  whatever the file's size, an upload raises the process's memory by about 30 MiB at its peak and a
  download by about 14 MiB (PyMongo's: 135 MiB and 28 MiB), at less client CPU per MB. The files
  document is written last, so a partial file is never visible; an upload that is cancelled or
  whose source raises, or that is refused because the id is taken, deletes its chunks, and a write
  that fails otherwise leaves them invisible, as the specification asks. Ids are `ObjectId` unless the bucket is opened with `id_type=` (`str`, `int`,
  `uuid.UUID`, `object`), and are matched with `$eq`; `metadata` is encoded strictly. One task
  reads a download at a time (a read another task starts meanwhile raises `RuntimeError`). The first
  write of an empty bucket creates its two indexes, as the drivers do (`ensure_indexes()` as a
  deployment step). Every command goes through the client's operations (telemetry, `collect()`,
  middleware, the in-memory MongoDB), with sessions and transactions. New errors:
  `bsonic.GridFSFileNotFoundError` (a `DocumentNotFoundError`) and `bsonic.GridFSCorruptFileError`
  ([ADR 0039](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0039-gridfs-buckets.md), [files guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/gridfs.md),
  [#149](https://github.com/kalaspuff/bsonic/issues/149)).

- **`delete(..., returning=False)`**: `repo.delete(instance or id, returning=False)` and
  `instance.delete(returning=False)` send `deleteOne` rather than `findOneAndDelete` and return
  whether they deleted the document (`False` when it was gone already; `True` when the instance's
  earlier delete, whose outcome was unknown, is found applied, as `batch_delete()` counts it), for
  callers that only want it gone. The version check, `condition=`, the `before_delete`/`after_delete` hooks and the delete
  rules of references are those of `delete()`, whose default of returning the deleted document is
  unchanged ([#141](https://github.com/kalaspuff/bsonic/issues/141)).

- **Delete rules of references**: `field(on_delete="cascade" | "nullify" | "pull" | "deny")` on a
  field of references (and `bsonic.OnDelete(...)` in a pydantic model's `Annotated`) says what a
  delete of the document it refers to does to the documents that hold it; `"ignore"`, the default,
  leaves them as before. Every delete of the referenced model (`delete()` of an instance or by id,
  `find_one_and_delete()`, `delete_many()`, `Query.delete()`, `tx.delete()`, `tx.delete_many()`)
  applies them in one transaction with it (the session's, when one is in progress): cascades
  follow their own rules level by level, delete each document once and stop at 32 levels, and
  `"deny"` refuses with the new `bsonic.ReferencedError` (a `ConditionalCheckFailedError` that
  names the model and the field), nothing deleted. Batches refuse such deletes before any I/O,
  `rules=False` deletes without the rules, and `atomic=False` applies them without a transaction,
  which a standalone server otherwise refuses (`UnsupportedTopologyError`; an `atomic=False` delete
  whose outcome was unknown writes its rules when a later `delete()` finds it applied). The rules are those of
  the model classes that exist: `bsonic.import_models("myapp.models")` imports a package's modules
  as a process starts. The index lint warns (`"delete_rule"`) about a field with a rule that no
  index starts with. A model that no rule refers to deletes as before, with one command
  ([ADR 0038](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0038-delete-rules-of-references.md),
  [#142](https://github.com/kalaspuff/bsonic/issues/142)).

- **`repository=` class keyword**: `class Account(bsonic.Model, collection="accounts",
  repository=AccountRepository)` makes `client.model(Account)`, `session.model(Account)` and the
  model's own calls (`Account.find()`, `Account.get()`, `Account.create()`, instances' `save()`,
  `bsonic.use()`) build that `Repository` subclass, so the soft-delete and domain-query patterns
  no longer depend on every call site using it. Subclasses of the model, polymorphic ones too,
  inherit it unless they give their own; it is checked when the class is created (a `Repository`
  subclass, of this model or a base of it), and a repository written before its model names it as a
  string (`Repository["Account"]`). Type checkers cannot tell which class a keyword names, so they
  still infer `Repository[Account]` for `client.model(Account)` (the guide shows
  `typing.cast`) ([#147](https://github.com/kalaspuff/bsonic/issues/147)).

- **`repo.without_hooks()`**: a repository whose writes of instances skip the `before_*` and
  `after_*` hooks (`create`, `put`, `save`, `update`, `delete` and the `batch_*` methods), or only
  the hook methods it names (`repo.without_hooks("send_welcome")`), for backfills, imports and
  repairs that must not send emails or evict caches. Validators, automatic fields, version and
  unique checks, the rules across the fields of an update and every error still apply, and
  `after_load` hooks still run. A name that is no write hook of the model raises `ValueError`.
  Batch writers and transactions have `with batch.without_hooks():` and `with tx.without_hooks():`
  for the writes queued in the block ([#152](https://github.com/kalaspuff/bsonic/issues/152)).

- **`Query.collation()`, `allow_disk_use()`, `read_preference()` and `await Query.explain()`**
  (and `Collection.explain()`): a model query can use its own collation index
  (`Contact.find(client, Contact.name == "ada").collation({"locale": "en", "strength": 2})` is a
  case-insensitive lookup and sort through `bsonic.Index("name", collation=...)`), let a large sort
  use the disk, and be served by other members of a replica set, as `Collection.find()` and
  `Aggregation` already allowed. The options go with every read of the query (iteration, `first()`,
  `count()`, `exists()`, `distinct()`, `ids()`, `page()`, `pages()`, and the projected and raw
  reads), and the collation also with `update()` and `delete()`; a page cursor is of the collation
  of its query. `explain(verbosity="queryPlanner")` returns the server's plan as a `QueryPlan`
  (an `ExecutionPlan`, with `executionStats`, for `"executionStats"` and `"allPlansExecution"`),
  so that a hinted or collated query can be checked to read through its index. The in-memory
  MongoDB keeps refusing non-simple collations, and `explain`, by name
  ([#145](https://github.com/kalaspuff/bsonic/issues/145)).

- **Writes by filter where applications expect them**: `tx.update_many(filter, *actions,
  upsert=False, model=None)` and `tx.delete_many(filter, model=None)` register them in
  `client.transaction()` (the model comes from the paths of the filter and the actions, or
  `model=`; the cascade of the moving guide is now `tx.delete(ada)` and `tx.delete_many(...)`);
  `Query.update(*actions)` and `Query.delete()` are `update_many()` and `delete_many()` with the
  query's filter, and refuse a query that has a `sort()`, `skip()`, `limit()`, a projection or no
  condition, which they would ignore or apply to every document; and
  `Repository.update_many(..., upsert=True)` inserts a document with the defaults that
  `update(id, upsert=True)` gives ([#143](https://github.com/kalaspuff/bsonic/issues/143)).

- **`Query.pages()`** (and `ProjectedQuery.pages()`): an async generator of the pages of a query,
  with the pages and cursors that the loop of `page()` and `after(page.cursor).page()` gives, read
  from one server cursor with the next batch read ahead (`prefetch()`). It refuses what `page()`
  refuses before any request, except `limit()`, which is the number of documents in all and cuts
  the last page; leaving the loop closes the cursor ([#128](https://github.com/kalaspuff/bsonic/issues/128)).

- **`add_to_set()`, `set_now()`, `rename_to()` and `rename_from()`** update actions: `$addToSet` on
  list fields (`User.tags.add_to_set(["a", "b"])`; sets keep `add()`), `$currentDate` of type `date`
  for `datetime` fields (`User.seen.set_now()`: the server's time, in the millisecond datetimes
  store), and `$rename` between a field and a stored key that no field declares
  (`User.nick.rename_from("old_nick")`, for migrations). Values are checked when the action is
  built, and a key name is checked as every stored key is, so it never becomes an operator or a
  path; they are in the tables of the queries guide and the design notes, and the moving guide no
  longer sends them to `raw_update()` ([#157](https://github.com/kalaspuff/bsonic/issues/157)).

- **`client.verify_indexes(*models, module=None, strict=False)`** and **`MissingIndexError`** (a
  `ConfigurationError`): a start-up or readiness check that the indexes models declare exist.
  Nothing creates indexes as a side effect, so a forgotten `ensure_indexes()` step left
  `field(unique=True)` silently unenforced; `verify_indexes()` does what `plan_indexes()` does,
  changes nothing, returns the same report, and raises the error naming each model and index when a
  unique or TTL index is missing (a TTL that differs counts as missing; with `strict=True` every
  declared index must exist, an index adopted under another name counts as present). It is in the
  deployment guide's checklist and the moving guide's checks ([#144](https://github.com/kalaspuff/bsonic/issues/144)).

- **`bsonic.schema_of(Model)`**: a frozen, read-only description of what a model class declares,
  for admin pages, serializers, documentation generators and API layers: the collection and
  database, the id, every field (stored name, type, default, constraints, `unique`, `secret`,
  references and `on_delete`, where it was declared), stored properties, the indexes as
  `ensure_indexes()` creates them, the shard key, polymorphic entities and the class options. The
  same for `Model`, `Document`, `PydanticModel` and the pydantic models they embed, with no I/O;
  `print()` shows a table. It is the way to ask a class what it declares, rather than its
  `__bsonic_*` attributes ([ADR 0043](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0043-schema-of-describes-what-a-model-declares.md),
  [#126](https://github.com/kalaspuff/bsonic/issues/126)).

- **Default factories that take the fields before them**: `field(default_factory=...)`,
  `bsonic.ttl()` and `bsonic.id_field()` of native models take a factory with one parameter, the
  dict of the validated values of the fields declared before it, as pydantic's does
  (`end: Attr[datetime] = field(default_factory=lambda values: values["start"] + timedelta(days=1))`).
  A stored document that lacks the field runs it with the values the document holds; factories
  without a parameter are called as before ([#125](https://github.com/kalaspuff/bsonic/issues/125)).

- **`store_none=False` leaves `None` out of stored documents** ([ADR 0045](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0045-leave-none-out-of-stored-documents.md)):
  a class keyword (every optional field of the class; subclasses inherit it, `store_none=True`
  turns it off) and a field option (`field(store_none=False)`, `bsonic.StoreNone(False)` in
  pydantic models) that write no key for a `None` rather than a null. `save()` of a field that
  became `None` sends an `$unset`, as does `Path.set(None)` (so `on_delete="nullify"` removes the
  key), upserts insert no key for it, and `set_on_insert(None)` is refused; reads give `None` for a
  missing key, and `== None` matches both. The class keyword leaves the id and the fields that
  cannot be `None` alone; a field that could not read back as `None` is refused when the class is
  created (`field(store_none=False)` on the id or on a field that cannot be `None`, and an optional
  field whose default is not `None`, with the class keyword too), and `bsonic.schema_of()` shows
  the option. Nulls are still stored by default
  ([#154](https://github.com/kalaspuff/bsonic/issues/154)).

- **`bsonic.Binary` fields**: `Attr[bsonic.Binary]` (optional, in lists and sets) stores binary data
  of the value's subtype and reads it back with that subtype, for every subtype from 0 to 255;
  `field(subtype=5)` or `field(subtype=(0, 128))` limits the subtypes, and `min_length=` and
  `max_length=` the data (`bsonic.BinaryOptions(...)` on a pydantic field). `bytes` stays subtype 0
  and `UUID` subtype 4 ([#153](https://github.com/kalaspuff/bsonic/issues/153)).

- **Strawberry GraphQL** (`bsonic[strawberry]`, the new optional module `bsonic.strawberry`):
  `bsonic.strawberry.type(model=Order)` and `input(model=...)`, with Strawberry's own arguments,
  make `strawberry.auto` fields of a `Ref` or an `ObjectId` (alone, optional or in a list) a GraphQL
  `ID`, where Strawberry's decorator failed on a `Ref` when the schema was built; they read
  annotations written as text (`from __future__ import annotations`).
  `bsonic.strawberry.ref_loader(convert)` is a `DataLoader` over `bsonic.fetch_refs()`: the objects
  that references point to cost one query per model for a request
  ([#187](https://github.com/kalaspuff/bsonic/issues/187)).

- **`bsonic.InvalidCursorError`** (a `BsonicError` and a `ValueError`, so existing `except
  ValueError` code keeps working): `after()` of a cursor that is not a page's of the query's order,
  with a message that says to pass a page's cursor back as returned and to answer 400 for one that
  came in a request.

- **The documentation ships in the package**: the guides, the reference, the skill for
  applications and `llms.txt` are in every wheel and the sdist, so that an agent working offline
  from an installed package reads what a reader of the repository reads. `bsonic guide --list`
  lists the pages, `bsonic guide <page>` prints one (`bsonic guide patterns`, `bsonic guide
  errors`) and `bsonic guide <page>#<section>` one section; a bare `bsonic guide` still prints the
  usage guide ([ADR 0044](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0044-the-documentation-ships-in-the-package.md),
  [#211](https://github.com/kalaspuff/bsonic/issues/211)).

- **How APIs change**: until bsonic's first production user, a rename or removal may break
  without a deprecation period; it is marked as breaking and its upgrade is in these notes. After
  that, an API that is renamed or retired keeps working for one minor version, with a
  `DeprecationWarning` that names its replacement and the version that removes it (type checkers
  flag it too), and the changelog lists it under "Deprecated". Nothing is deprecated in this
  release.
- **`Page.has_more`** (whether documents follow a page, as dynamoxy names it) and
  **`instance.update(..., returning=False)`**, which sends `updateOne` and reads nothing back, as
  the repository's `update()` does.

### Changes in behaviour

- **The fields bsonic sets are not input of a `PydanticModel`'s validation**: `model_validate()`,
  `model_validate_json()`, the constructor and nested models refuse a value other than `None` for
  a field marked `bsonic.CreatedAt()`, `UpdatedAt()` or `Version()` (by its name or alias), as they
  refuse `_id`, so a request body validated into the model cannot set `created_at`, which `put()`
  keeps. Assignments in code set them, as an import or a migration does, and `from_document()`
  reads a stored document.
- **An `after_*` hook that raises no longer skips the others**: every `after_save`,
  `after_update` and `after_delete` hook of the model and the client runs, and the first error is
  raised after them with a note that the write was applied (not undone) and which other hooks
  raised. A `before_*` hook that raises still aborts the write.
- **A `PydanticModel` refuses a naive datetime where it comes in**: its plain `datetime` fields
  (also `datetime | None`, and in lists, sets, tuples and dicts) are declared `AwareDatetime` for
  pydantic, so `Model(at=datetime(2026, 1, 1))` and `model.at = naive` raise pydantic's
  `ValidationError` ("Input should have timezone info"), as native models refuse a naive datetime at
  assignment. Before, the model took it and the write refused it (`InvalidDocumentError`), so the
  mistake showed up late. A field with `Annotated` metadata (constraints, a codec), a
  `@field_validator` or `validate_default` is left as declared (a validator may make a naive value
  aware); a model that needs naive values in a plain `datetime` field never could be written.
  `Model.model_fields["at"].annotation` is now `AwareDatetime` for such fields
  ([#162](https://github.com/kalaspuff/bsonic/issues/162)).
- **`DocumentTooLargeError`**, a `ValidationError`, for a document or update over the 16 MiB a
  server stores. Before, such a document raised a plain `ValidationError` (from the driver's check
  or the in-memory MongoDB's), or a `WriteError` or `CommandError` with code 10334, 17419 or 17420
  that only its message told from other refusals. bsonic now refuses `insert_one()`,
  `insert_many()`, `replace_one()` and `find_one_and_replace()` of a document over the limit as
  soon as it is encoded, before it connects (the writes of a batch or a transaction are refused by
  the driver or the server, as before), and the server's `BSONObjectTooLarge` of a write becomes
  it too: a handler of `WriteError` or `CommandError` no longer catches those, a handler of
  `ValidationError` does. Its message names the sizes, never the values; it is in the error tree,
  the errors reference, the usage guide and the limits of the deployment guide
  ([#129](https://github.com/kalaspuff/bsonic/issues/129)).

### Bug fixes

- **A value stored as a regular expression is refused where MongoDB would read it as a pattern**:
  `$in`, `$nin`, `$all` and `$pull` take a regex among their values as a pattern, so a value whose
  codec stores it as one (a `Tag(".*")` from a request) matched every string through `is_in()`,
  `not_in()`, `contains_any()`, `contains_all()`, `discard()` or `==` of a set. These now raise
  `ValidationError` for such a value, where they sent it; `==` and `contains()` compare it as a
  value, one at a time ([#230](https://github.com/kalaspuff/bsonic/pull/230)).

- **A field that `only()` or `exclude()` read, and the document lacks, reads as its default**: a
  projected field that is absent from the stored document (written before the field existed, or by
  another writer) raised `FieldNotLoadedError` although the projection asked for it. It now gives
  the field's default, as a whole read does, and `save()` and `update()` of the partial instance
  compare with it as after a whole read; a default that needs a field the projection left out
  leaves the field unread ([#256](https://github.com/kalaspuff/bsonic/pull/256)).

- **A document that holds keys of other writers can be saved**: a stored `dict` or `Any` field with
  a key MongoDB reads as a path or an operator (`"example.com"`, `""`), which other writers store
  (hostnames as keys), could be read, but `save()`, `update()` of the instance and `put()` raised
  `InvalidDocumentError` for any change. The keys the stored document holds now pass when it is
  written back, and a new such key is still refused. A document stored before an automatic field
  existed (`version()`, `created_at()`) now says so where it said the instance was never written.

- **A change stream ended after the primary of a replica set stepped down, rather than resuming**:
  MongoDB 9.0 answers the `getMore` of a stream on a primary that stepped down with
  `InterruptedDueToReplStateChange` (11602) and no `ResumableChangeStreamError` label, and bsonic
  resumed only after labelled errors, so the next read raised `CommandError`. Streams now also
  resume after the codes the change streams specification lists as resumable (the state-change,
  shutdown and network codes), from their last token, as after a labelled error (found by the
  failover tests, [#209](https://github.com/kalaspuff/bsonic/issues/209)).

- **Values that a native model's field changed or could not write as it took them** (found by the
  property tests of the model layer): a `float` field rounded an `int` that a double cannot hold
  exactly (`2**53 + 1` became `9007199254740992.0`), and now refuses it, naming `int` and `Decimal`
  ([#200](https://github.com/kalaspuff/bsonic/issues/200)); an `Enum` field took `True` for a
  member whose value is `1`, `1` for `True` and `1.0` for `1`, which a read of the field refuses,
  and now takes values of the type of its members' values only
  ([#201](https://github.com/kalaspuff/bsonic/issues/201)); `bsonic.EpochMillisCodec` took a
  datetime of whole milliseconds in a time zone whose offset has microseconds, then refused to
  write it, and now checks the milliseconds of the time in UTC
  ([#202](https://github.com/kalaspuff/bsonic/issues/202)); and `==` on a `set[float]` field
  missed a stored set of several NaNs, since it counted them as one element
  ([#203](https://github.com/kalaspuff/bsonic/issues/203)).

- **A change event with a string that is not valid UTF-8 lost its whole batch in a change stream of
  dicts**: `collection.watch()`, `database.watch()` and `client.watch()` raised
  `InvalidResponseError` for the batch, and the other events in it were dropped without a sign.
  The error is now raised by the read that reaches that event alone, the events around it are read,
  and the stream's `resume_token` is past it; a model's stream raised `ChangeDecodeError` already
  ([#176](https://github.com/kalaspuff/bsonic/issues/176)).

- **Clearer errors** ([#162](https://github.com/kalaspuff/bsonic/issues/162)): a UUID that is not
  16 bytes long says so (it said "got binary subtype 4"), and binary subtype 3 from older drivers
  points to `codec=bsonic.UUIDCodec(legacy=...)`, which reads it; an `$inc` that overflows an int64
  (`update()`, `find_one_and_update()`, `update_many()` and `Query.update()`) names the model and the
  fields, with the server's code and message kept; the path of an error in an over-deep or cyclic
  document is cut in the middle (`S.d.a.a.a.a.a…(88 more levels)…a.a`); and the constraints guide
  says that an unversioned `save()` replaces a list whole, so two writers that append lose one
  append (use `bsonic.version()` or `update(...append(...))`).
- **A write leaves the containers of a native model as stored**: a datetime, timedelta, `float` or
  `Decimal` put into a list, dict or set in place (`item.times.append(moment)`, `item.weights.append(3)`),
  or into an embedded document's container, stayed as the program made it on the instance after
  `create()`, `put()`, `save()` or a batch (a microsecond datetime stayed at 123456 µs while the
  document held 123000, and the instance differed from a re-read). The instance now holds what a read
  returns, as `PydanticModel` instances already did; only models that have such fields look
  ([#161](https://github.com/kalaspuff/bsonic/issues/161)).
- **A document with a string that is not valid UTF-8 fails only its own read**: a document written
  by another writer whose driver stored invalid UTF-8 broke every read of it with
  `InvalidResponseError: invalid BSON: a string is not valid UTF-8`, and `on_decode_error("skip")`
  could not skip it. It is now a `DocumentDecodeError` like any document that does not fit its
  model (it names the field, as `tags[1]`, never the bytes), so `"skip"` and a function cover it, and
  the error a read raises names the `_id`, the collection and how to read on
  ([#158](https://github.com/kalaspuff/bsonic/issues/158)).
- **A write of a model that holds a `Ref` to an instance that was never written is refused**:
  `create()`, `put()`, `save()`, `update()` (a `set()` or an append of the reference), batches and
  transactions raise `ValidationError` naming the field and saying to create the referenced
  instance first, before any I/O, instead of storing an id nobody wrote (the dangling reference
  showed up much later as `None` from `fetch()`). An instance a repository read or wrote, or that
  the same batch or transaction writes, counts as written; references built from an id are never
  checked, and models without references are not slowed ([#148](https://github.com/kalaspuff/bsonic/issues/148)).
- **`PydanticModel.model_validate({"_id": ...})` no longer gives the instance a new id**: the
  stored key of the id is not an input key, and `model_validate()`, `model_validate_json()`, the
  constructor and nested models now raise a pydantic `ValidationError` for it (before, the key was
  ignored and a fresh id generated, so a following `put()` created a second document). The message
  says to use the id field's name or `from_document()` for a stored document; a field that declares
  the alias `_id` takes it ([#151](https://github.com/kalaspuff/bsonic/issues/151)).
- **Model classes are freed**: a model class (or embedded document class) that nothing refers to
  any more, such as one a function or a factory defines, is freed by Python's garbage collector,
  with its schema. bsonic's native description of its fields referred to the class in a cycle the
  collector could not see, so every such class stayed alive for the life of the process
  ([#98](https://github.com/kalaspuff/bsonic/issues/98)). A client keeps the models it was used with
  for as long as it lives, and a polymorphic model keeps its subclasses' entities.

### Performance

- **One runtime thread by default while the GIL is enabled**: every command costs the client
  6 to 10 µs less CPU (of about 80 µs on the benchmark's machine), its time unchanged. With two
  worker threads or more, Tokio woke a second idle worker for each call that came from an event
  loop, and again as the driver finished the command; with the GIL, the event loops of a process
  take turns, and one thread keeps up with them. A call answered without a round trip (a cached
  `server_version()`) costs about 8 µs more. Free-threaded Python without the GIL keeps 2 to 4
  workers, and `BSONIC_WORKER_THREADS` still sets the number: two raise the peak rate of a process
  that keeps hundreds of small commands in flight on CPUs of its own by 18 to 20%
  ([#138](https://github.com/kalaspuff/bsonic/issues/138)).

- **A pipe wakes the event loop**: the runtime thread that finishes a call wakes the event loop
  through a pipe rather than a Unix socket pair, which costs every call 1 to 3 µs less CPU, and a
  little less time ([#138](https://github.com/kalaspuff/bsonic/issues/138)).

- **The in-memory MongoDB finds a write's document by its `_id` index**: `{_id: {$eq: id}}`, the
  filter of every model write by id, read the whole collection, so deletes, updates and saves by id
  in tests took time in proportion to the collection's size; they take the one candidate from the
  index, as `{_id: id}` did.

### Known limitations

- **Reads that pydantic validates cost more than in 0.2.0**: about 0.6 µs per document, for the
  model validator that refuses `_id` (and now the fields bsonic sets) as input, which pydantic
  calls for every document too (`find 100,000` with `validate_reads=True`: 616 ms of client CPU,
  against 468 ms in 0.2.0's tables). Exact models, which bsonic builds without pydantic's
  validation, are not affected ([#244](https://github.com/kalaspuff/bsonic/issues/244)).

### Documentation

- **Moving from another ODM** (MongoEngine and Beanie): the concepts side by side, the code of each
  in bsonic's, and the traps that change data or results without an error after a port (`ref.id`
  of a target with a field `id`, equality of references and instances, JSON of references,
  indexes that exist only after `ensure_indexes()`, saves that never cascade).
- **Performance against other ODMs**: `scripts/benchmark_odms.py` and the tables of the
  performance guide compare bsonic with MongoEngine, Beanie and odmantic on the same documents and
  server.
- **Recipes of a web application** in the usage guide (`bsonic guide`): FastAPI, soft delete with a
  `repository=` class, versions from the client, filters and pages from query parameters, a job
  claim, GridFS in a handler, GraphQL without N+1, and tests on the in-memory MongoDB.
- **The same fields in two collections** are an abstract base with a model of each collection
  ([ADR 0041](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0041-a-subclass-keeps-its-bases-collection.md)): a subclass that names
  another collection stays refused, with a message that shows the pattern.

- **Sequences** (the "Sequences" section of the patterns guide): a counter document and one atomic
  `find_one_and_update(..., upsert=True, return_document="after")` as the replacement of
  MongoEngine's `SequenceField`, a start value with `set_on_insert`, why numbers have gaps and are not
  in commit order, and transactions for gap-free ones. Native models get no `to_json()` or
  `from_json()`: the moving guide shows `to_dict()` with `json` and points to pydantic's JSON for
  `PydanticModel` ([#159](https://github.com/kalaspuff/bsonic/issues/159)).

### Tests

- **Property tests of the model layer** (Hypothesis): every field kind's values round-trip exactly
  or are refused with a `ValidationError`, through encoding and decoding and through a write, a
  read, a `save()` and `==` on the deployment.
- **Malformed input**: every decoder of the native module, and the binding's BSON walker, take
  arbitrary bytes and mutated documents and raise a typed error, never a panic.
- **Failover**: tests step a replica set's primary down, or kill it, while writes, transactions,
  change streams and cursors run, and check that each write is applied once or raises
  `WriteOutcomeUnknownError`, transactions are all or nothing and streams resume.
- **Soak**: `scripts/soak.py` runs about a million mixed operations and checks that memory, objects,
  file descriptors and the client's gauges hold steady (in CI on the in-memory MongoDB and a replica
  set).

## [0.2.0] - 2026-12-06

bsonic 0.2.0 models more of what applications store, and reads less of it: references between
models, partial and raw reads, stored properties, epoch-millisecond datetimes, any field as a
model's id, `distinct()` and `ids()`, a default client for model calls, and a pytest plugin for the
in-memory MongoDB. Writes whose outcome the caller never saw are settled correctly, a forked child
no longer hangs, and `update()` of an instance now respects a model's rules.

**Upgrading from 0.1.0.** Nothing in the API was removed or renamed. Check these (details below,
under "Changes in behaviour"): an `update()` of an instance's fields that breaks a
`@bsonic.validator` (or a pydantic model validator) now raises `ValidationError` instead of being
applied; `@bsonic.validator` or `@bsonic.upgrade` stacked with another decorator raises `TypeError`
as the class is created; a `MemoryStore` made before `fork()` refuses in the child
(`ShutdownError`) and must be created there; a suite that turns warnings into errors may see
`IndexWarning`s from `ensure_indexes()`; and code that caught `WriteOutcomeUnknownError` from
`BatchWriter.update()` as it queued an update now finds the failure in `BatchWriteError.failed`.

### Features

- **References between models** ([ADR 0034](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0034-references-between-models.md)).
  `customer: Attr[bsonic.Ref[Customer]]` (`customer: bsonic.Ref[Customer]` in a `PydanticModel`)
  stores the id of a `Customer` document, in the exact type of its id, and holds a `bsonic.Ref`:
  `order.customer.id`, `await order.customer.fetch()` (`Customer | None`, through the client passed,
  else what read the order, else the default client), and `order.customer.value`, what the last fetch
  found. Fields take `bsonic.Ref(ada)`, `bsonic.Ref(Customer, ada_id)`, and at run time the instance
  or the id; lists and optional references work too. `await bsonic.fetch_refs(orders, Order.customer)`
  fetches the references of many instances with one read per model and fills their values.
  Conditions take an instance, a reference or an id (`Order.customer == ada`), and an aggregation's
  `lookup(Order.customer, into="customer")` joins the documents references point to. Pydantic models dump
  the id, and their JSON schemas describe it. Decoding a reference costs what decoding its id costs.
  Nothing is loaded, saved or deleted implicitly (`bsonic.RefNotFetchedError` for a value nothing
  fetched).
- **Partial and shaped reads** ([ADR 0029](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0029-partial-and-shaped-reads.md)).
  `Query.only(*fields)` and `Query.exclude(*fields)` read partial instances, which always read the
  id, the version, the shard key and the type attribute: a field not read raises
  `FieldNotLoadedError`, `save()` writes only the changes to the fields read, and `put()`,
  `create()` and `copy()` refuse them. `Query.read_only()` reads instances that keep no copy of
  their bytes, which `save()` and `update()` refuse. `Query.project(Class)` reads only the fields of
  a smaller `bsonic.Document` or pydantic `BaseModel` into its instances, and `Query.raw()` reads
  `bsonic.RawDocument`s, now read-only mappings decoded on access (`RawBatch.raw_documents()`
  builds them). Reading 10,000 documents takes 0.18-0.65 of the client CPU of a whole read
  ([performance](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/performance.md#reading-less)).
- **Stored properties** ([ADR 0033](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0033-stored-properties-and-change-tracking.md)). A
  method marked `@bsonic.stored` (options `unique=`, `index=`, `stored_name=`) is a property whose
  value every write computes and stores under its name, so that conditions, sorts and indexes
  reach it (`Article.slug == "hello"`, typed `Attr[str]`); on a pydantic model it goes under
  `@computed_field`, which keeps it in `model_dump()`. Reads do not assign the stored value: the
  property computes it again. `save()` writes it when its value changed, and `update()` of an
  instance computes it from the values its `set()` and `unset()` actions give, in the same atomic
  write (other actions on the fields it reads are refused). For a model with stored properties,
  writes that do not hold the document (`update()` by id, `update_many()`,
  `find_one_and_update()`, `get_or_create()`) raise `ValueError`, and `only()` refuses one.
- **`bsonic.changed(instance)`**: the fields `save()` would write now (every field of a new
  instance; `created_at`, `updated_at` and `version` left out), for native and pydantic models.
  In `before_save` hooks it is what the save will send, in `after_save` hooks what it sent.
- `bsonic.attr()` of a path that type checkers already see as one (a stored property) keeps it
  `Attr[T]`.
- **A default client for model calls** ([ADR 0026](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0026-a-default-client-for-model-calls.md)).
  `Model.create`, `Model.get`, `Model.find`, `Model.aggregate` and `instance.create()` take the
  client (or a session) as an optional first argument: without one, they use the innermost
  `with bsonic.use(client):` block of the current context, else the process-wide
  `bsonic.set_default_client(client)` (`None` clears it), and raise `TypeError` before any I/O
  when there is neither. A client passed explicitly always wins, and instances stay bound to the
  client that read or wrote them. The methods of instances no repository read or wrote (`save()`,
  `delete()`, `refresh()`, ...) use the current client too, where they raised `RuntimeError`.
  `bsonic.current_client()` returns that client, for transactions, batch writers and the
  collections of dicts. Type checkers infer the same results in both forms. dynamoxy has the same
  API.
- **Datetimes stored as epoch milliseconds** ([ADR 0032](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0032-datetimes-as-epoch-milliseconds.md)).
  `bsonic.EpochMillisCodec()` stores a `datetime` field as a 64-bit integer of milliseconds since
  1970-01-01 in UTC, as other programs store `Date.now()`: `field(codec=bsonic.EpochMillisCodec())`,
  or `bsonic.UseCodec(bsonic.EpochMillisCodec())` on a pydantic field. It is exact: naive datetimes
  and microseconds that are not whole milliseconds are refused, and reads take integers and whole
  doubles. Conditions and sorts compare the stored milliseconds. `bsonic.created_at()` and
  `bsonic.updated_at()` take `codec=` (`CreatedAt()`/`UpdatedAt()` a `UseCodec`), and every write of
  their time follows it; a TTL index on such a field (`TTL()`, `Index(expire_after=...)`) is refused
  when the class is created, since MongoDB expires documents only by BSON dates.
  `bsonic.EpochMillisCodec.now()` is the time now in UTC truncated to whole milliseconds, for
  defaults (`default_factory=bsonic.EpochMillisCodec.now`) and the bounds of conditions, which
  `datetime.now(UTC)` would fail with its microseconds
  ([#113](https://github.com/kalaspuff/bsonic/issues/113)).
- **Distinct values, ids and empty queries** ([ADR 0028](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0028-distinct-values-ids-and-empty-queries.md)).
  `Query.distinct(path)` reads the distinct values of a field among the documents a query matches
  (MongoDB's `distinct`), typed by the path and decoded with the field's type: a `list[str]` field
  gives its elements, a stored null is `None`, and the values come in MongoDB's order. It reads
  with the query's session, read preference, read concern, timeout, comment and (from MongoDB 7.1)
  hint, and refuses `skip()` and `limit()`, which `distinct` cannot apply. `Query.ids()` reads the
  ids alone, typed as the model's id. `limit(0)` is no documents rather than a `ValueError`: reads
  return `[]`, `None`, 0 or `False` and send nothing. `Collection.distinct(key, filter)` is the
  form for dicts, and the in-memory MongoDB runs `distinct` (and the `distinct` command), with
  differential cases against MongoDB 7.0 and 8.0. `ids(path)` takes the path of the model's id for its static type
  (`ids(Account.internal_id)` is a `list[ObjectId]`) and refuses another path with `TypeError`;
  without a path it is typed `list[Any]`.
- **The id under any name** ([ADR 0030](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0030-the-id-under-any-name.md),
  [#84](https://github.com/kalaspuff/bsonic/issues/84)). Any one field of a model may be its id,
  stored as `_id`: `slug: Attr[str] = bsonic.id_field()`, `field(stored_name="_id")`, or
  `Annotated[..., bsonic.Id()]` and `bsonic.StoredName("_id")` on a pydantic model, where they
  raised `TypeError` ("name it id"). Everything that knows the id follows the field: `get()`,
  `batch_get()`, `ids()`, conditions and sorts on its path (sent as `_id`), the writes of
  instances, batches, transactions, partial reads, page cursors, shard keys and change events. Such
  a model has no field `id` (`Model.id` raises `AttributeError` naming the id; there is no alias),
  and a field named `id` that it declares is an ordinary one, stored as `id`, with indexes of its
  own: an `ObjectId` `internal_id` as `_id` next to an application id `id` with a unique index. The
  field named `id` stays the id when no other field is declared one. Two ids, and an id with
  `unique=True`/`index=True` (`Unique()`, `Indexed()`), raise `TypeError` when the class is
  created; an embedded document's `id_field()` too.
- **Discriminators inferred from `Literal` tags** ([ADR 0031](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0031-inferred-discriminators-and-typed-ids.md)).
  A union of embedded documents without `discriminator=` (`Attr[Card | Transfer]`, or a pydantic
  `Card | Transfer`), which raised `TypeError` when the class was created, takes the field that each
  member declares as a `Literal` of one value of its own, under the same name, as `discriminator=`
  would name it: reads, writes and conditions are the same. A union whose members have several such
  fields must name one; one whose members have none is refused as before.
- **A pytest plugin** (`pytest_plugins = ["bsonic.testing.pytest"]`, opt-in: no entry point, and
  pytest is no dependency of the package). `bsonic_client` is a new in-memory MongoDB client for
  each test, closed after it; `bsonic_use` runs the test inside `bsonic.use(client)`
  (`bsonic_use = true` does it for every test); `bsonic_store` and `bsonic_client_options` shape
  it; `bsonic_index_modules` ensures the indexes of the models of some modules before each test;
  `--bsonic-uri` or `BSONIC_TEST_URI` runs the same tests on a server, each in a database of its
  own that is dropped after it, and `@pytest.mark.bsonic_server("reason")` skips what needs one
  otherwise. It works with pytest-asyncio (auto and strict), anyio and pytest-xdist. A name in `bsonic_index_modules` that cannot be imported, or a module that defines no models,
  fails the test's setup instead of ensuring nothing.
- **A registry of declared models**: `bsonic.declared_models()` lists the concrete models defined
  so far (`module=` limits it; models defined inside functions are left out), and
  `client.ensure_indexes()` and `client.plan_indexes()` take them when given no models, or those
  of `module=`. `bsonic.testing` is a package now (`bsonic.testing.memory_client` and the rest are
  where they were).
- **An index lint**: `client.plan_indexes()` and `client.ensure_indexes()` warn
  (`bsonic.IndexWarning`, and `report.warnings` with the new `bsonic.IndexLint`) about a declared
  index that starts with the id (the id is unique already) and about one that another index starts
  with (same partial filter and collation; unique, TTL and hidden indexes are never redundant).
  The indexes are created all the same; `bsonic.Index(..., allow="id_prefix")` or
  `allow="redundant"` silences one, and `warnings.filterwarnings` all of them.
- **In-memory MongoDB**: the `let` variables of `aggregate()` (and of a model aggregation's
  `let()`) run as on a server: each is evaluated once, in order, before any document is read, and
  every stage reads it as `$$name`, with MongoDB's errors for undefined variables, invalid names
  and variables that read a field ([#44](https://github.com/kalaspuff/bsonic/issues/44)).

### Changes in behaviour

- **`update()` of an instance runs the rules across fields.** An `update()` of an instance whose
  actions all set or remove fields (`set()`, `remove()`, paths into embedded documents) now runs the
  model's `@bsonic.validator` methods, or a `PydanticModel`'s model validators, on the instance with
  those values applied, before anything is sent, as assigning the fields and calling `save()` would.
  A rule that refuses raises `ValidationError` and sends nothing, in a `BatchWriter` and a
  transaction too. Such an update that broke a rule was applied in 0.1.0 (and on a pydantic model
  the document it returned then failed to read). Other updates (increments and the other actions,
  pipelines, updates by id, `update_many()`, `find_one_and_update()`) cannot run the rules, since
  only the server knows their result: when the document one of them returns does not fit the model,
  its `DocumentDecodeError` now says that the update was applied, so that it is not sent again
  ([#109](https://github.com/kalaspuff/bsonic/issues/109);
  [ADR 0037](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0037-rules-across-fields-before-updates-of-instances.md)).
- **A `bsonic.testing.MemoryStore` made before `fork()` refuses in the child**, with `ShutdownError`
  as clients do, rather than wait for a lock that a command of the parent held: create a new store
  in the child. A forked child never waits for a lock or cache that the parent's threads held at
  the moment of `fork()` (see the fixes below).
- **Stacked decorators.** A method marked with several of `@bsonic.before_*`, `after_*` and
  `after_load` runs for each of those events, where only the outermost decorator counted in 0.1.0,
  silently. `@bsonic.validator` and `@bsonic.upgrade` stacked with another decorator, and
  `@bsonic.after_load` on an `async def`, raise `TypeError` when the class is created
  ([#83](https://github.com/kalaspuff/bsonic/issues/83)).
- **Batches settle unknown writes.** A batch settles an instance's earlier write whose outcome is
  unknown before it sends the instance's new one; `BatchWriter.update()` no longer raises
  `WriteOutcomeUnknownError` when it queues such an update, and a write whose earlier attempt a read
  cannot tell is reported in `BatchWriteError.failed` instead. `BatchWriteResult.found_applied` counts
  the writes that an earlier attempt applied. bsonic splits bulk writes and large `insert_many()`
  calls into commands itself, at or under the limits the driver splits at, and sends them one after
  another (the commands of an unordered `insert_many()` too).
  `WriteOutcomeUnknownError.document` is the document as stored when bsonic settled the write and a
  read could not tell, and `None` when nothing was read
  ([#38](https://github.com/kalaspuff/bsonic/issues/38);
  [ADR 0027](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0027-batches-settle-unknown-writes.md)).
- **`limit(0)` is no documents**, where it raised `ValueError`: reads return `[]`, `None`, 0 or
  `False` and send nothing.
- **Model methods use the current client.** The methods of instances that no repository read or wrote
  (`save()`, `delete()`, `refresh()`, ...) use the client of `bsonic.use()` or
  `bsonic.set_default_client()`, where they raised `RuntimeError`; with no default client set, every
  call behaves as before.
- **Index warnings.** `client.plan_indexes()` and `client.ensure_indexes()` emit
  `bsonic.IndexWarning` for a declared index that starts with the id or that another index starts
  with (the index lint above): a test suite that turns warnings into errors needs the index
  removed, or `allow=` on it.
- **`bsonic.testing` is a package.** `bsonic.testing.memory_client` and the rest are where they were.
- **`bsonic.RawDocument`** is a read-only mapping decoded on access (code that tests for `Mapping`
  must check for it first); `decode()` and `bytes()` work as before.

### Bug fixes

- **Cancelled writes.** A write whose task is cancelled just after the write finished, before the
  task took its outcome, reports it as an `operation.cancelled` event (applied, refused or
  unknown), as a write cancelled while it runs does ([#52](https://github.com/kalaspuff/bsonic/issues/52)).
  A cancelled batch, or a cancelled `insert_many()` of more documents than one command takes
  (100,000, or about 48 MB), finishes the commands it sent in the background and never sends the
  others, rather than being dropped where it was; its `operation.cancelled` event counts what its
  writes did (`applied`, `refused`, `unknown`, `unsent`), and the instances of a batch remember the
  writes that may have been sent. The read that settles a cancelled write (an instance's next write,
  a batch's settling) and `refresh()` wait until bsonic has finished that write in the background:
  before, a read could come before a write the server had not answered yet and find it not applied,
  so that a batch sent the write again and failed with `DocumentAlreadyExistsError` or a version
  conflict, and `refresh()` forgot a write that was still to land
  ([#38](https://github.com/kalaspuff/bsonic/issues/38),
  [#101](https://github.com/kalaspuff/bsonic/issues/101)).
- **`fork()`**: a child process forked while bsonic's runtime threads were ending cancelled writes
  could hang as it started, inside `os.fork()`, and one forked while another thread made bsonic's
  first call could hang on its own first call. A child now gets what it needs of its own and waits
  for nothing the parent's threads use, and bsonic's caches never wait for another thread.
- **Free-threaded Python**: a thread that registered its event loop with bsonic's bridge closed the
  wake-up sockets of every closed loop, which could crash uvloop's `close()`. A loop's sockets now
  close when the loop lets go of its reader, and a closed loop's pending calls are released by the
  thread that ran it, or once that thread exited ([#65](https://github.com/kalaspuff/bsonic/issues/65)).
- **In-memory MongoDB**: it refuses what a server refuses ([#66](https://github.com/kalaspuff/bsonic/issues/66)):
  collection names that start with `.`, writes to `system.*` collections and namespaces longer than
  255 bytes, `system.profile` and `system.views` in a transaction, and the read concerns
  `linearizable` and `snapshot` on a standalone topology; `$$NOW` is a constant of the command, and
  an aggregation whose results nest deeper than a server can return fails as it does, with errors of
  running a pipeline in the batch where a server reports them.
- `project()` refuses a plain `datetime` where the model stores epoch milliseconds, and the error of
  sorting by a name says to use a path, or `bsonic.path()` for a request's name.

### Known limitations

- The in-memory MongoDB keeps refusing collations other than the simple one: a server compares
  strings with ICU 57.1, whose orderings it would have to reproduce for about 100 locales
  ([ADR 0025](https://github.com/kalaspuff/bsonic/blob/main/docs/adr/0025-in-memory-collations.md)).
- The limitations of 0.1.0 about batches, cancelled writes and the `let` variables of the in-memory
  MongoDB are gone.

## [0.1.0] - 2026-12-04

First release.

bsonic is a typed, async MongoDB ORM for Python with a Rust core: models with typed fields, paths
and repositories on the official MongoDB Rust driver, and an in-memory MongoDB for tests. It
supports MongoDB 7.0 and later (standalone servers, replica sets and sharded clusters) on CPython
3.12 to 3.15 and the free-threaded 3.14t and 3.15t.

### Features

- **Client**: `bsonic.Client` on the official Rust driver: connection strings and SRV, TLS,
  authentication (SCRAM, X.509, PLAIN, OIDC on Kubernetes), server selection, a lazy connection pool, retryable reads and
  writes, `server_version()`, and settings checked before anything is sent.
- **Documents**: databases, collections (`insert_*`, `find*`, `update_*`, `replace_one`,
  `delete_*`, `find_one_and_*`, `count_documents`, `aggregate`, indexes, commands), cursors read
  in batches (a cancelled read leaves its batch to the next), the server's batches as raw BSON (`find_raw_batches()`), and BSON conversion in Rust
  for every BSON type. Updates without operators, replacements with them and malformed stages are
  refused before they are sent.
- **Models**: `bsonic.Model` and `bsonic.Document` with `Attr[T]` fields that pyright, mypy and
  pyrefly understand (constructor, values and paths), validated on construction and assignment:
  strings, numbers, decimals, bytes, aware datetimes, dates, durations, UUIDs, ObjectIds, enums,
  literals, collections, embedded documents, unions and discriminated unions, codecs for other
  types; constraints, validators, hooks, `created_at()`, `updated_at()`, `version()` and `ttl()`
  fields, undeclared keys kept or refused, renamed fields, upgrades of old documents, polymorphic
  models and `validate_reads=True`. A plan in Rust reads documents straight into instances.
  Values of `secret=True` fields stay out of the reprs of instances, conditions, updates and
  queries, and out of page cursors and the paths API clients choose.
- **Pydantic models** (`bsonic[pydantic]`): `bsonic.PydanticModel` is a pydantic model that is
  also a bsonic model, with `Annotated` markers (`bsonic.Id()`, `Unique()`, `Indexed()`, ...),
  plain `BaseModel`s as embedded documents, and reads built in Rust as `model_construct()` does
  unless pydantic's validation would change what reading gives.
- **Typed queries and updates**: conditions, sorts and update actions from paths
  (`User.age >= 18`, `User.visits.increment()`). Values are checked by their field and never
  read as operators, and guards keep bounds on the server. `bsonic.F()`, `bsonic.path()` (an
  allowlist for paths an API client chooses) and `raw_filter()`, `raw_update()` and
  `raw_pipeline()` reach past the types.
- **Repositories**: `client.model(User)` and `bsonic.Repository[User]` subclasses: reads by id,
  immutable queries with keyset pages, `create()` that never overwrites, `put()`, `save()` of
  what changed with a version check, `update()` with typed actions, `delete()`, conditions,
  upserts, `get_or_create()` and writes by filter. Instances write themselves (`await
  user.save()`).
- **Unique fields, indexes and shard keys** declared on models, checked against MongoDB's rules,
  created by `client.ensure_indexes()` (`plan_indexes()` reports what it would do); a taken value
  raises `UniqueConstraintError` naming the field.
- **Batches**: `batch_create()`, `batch_put()`, `batch_delete()` and `client.batch_writer()`,
  sent as one `bulkWrite` on MongoDB 8.0 and later (inserts alone as `insert` commands), with an
  outcome for each write (`BatchWriteResult`, `BatchWriteError`).
- **Sessions and transactions**: causally consistent sessions and snapshot reads,
  `run_transaction()` with MongoDB's retry rules, transactions of models (`client.transaction()`)
  whose `TransactionCanceledError` says what each write did, and sessions accepted wherever a
  client is.
- **Change streams** of collections, databases and clients, which resume after failovers and lose
  no change when a read is cancelled, and of models (`client.model(Order).watch()`) with typed changes and pre- and post-images.
- **Aggregations of models**: a pipeline builder with typed paths and accumulators, `$lookup` of
  models, paths checked through each stage, and results as dicts or result models decoded in Rust,
  checked when the pipeline is built against what its stages give (a group's `_id` that can be
  `None` needs a field that holds `None`).
- **Read preference, read concern and write concern** on a database, a collection or a call,
  checked before anything is sent.
- **Unknown outcomes**: a write sent without an answer raises `WriteOutcomeUnknownError`, not a
  retryable error; a model instance remembers it and its next write settles it.
- **Errors**: typed errors that keep the server's code and labels, say whether a retry may
  succeed, and pickle.
- **Observability**: structured events and logs, hooks, OpenTelemetry spans and metrics in the
  database conventions (`bsonic[otel]`), usage records (`bsonic.collect()`), middleware
  (`client.use()`) and `client.metrics()`. Document contents are never logged, and nothing is
  logged until the application configures logging (a `NullHandler` on `bsonic`). `close()` waits up
  to 5 seconds for async hooks still running (`client.hooks_timed_out`).
- **In-memory MongoDB for tests**: `bsonic.testing.memory_client()`, on a query engine in Rust
  that differential tests hold to MongoDB 7.0 and 8.0, with indexes, transactions, fault
  injection (`inject_fault()`), TTL purges and event capture. What it does not implement it
  refuses by name (`UnsupportedFeatureError`).
- **Packaging**: wheels for Linux (x86_64 and aarch64, glibc and musl), macOS and Windows, no
  required dependencies, safe Rust only, and a `bsonic` command (`bsonic guide` prints the usage
  guide for developers and AI agents; `version`, `events`).

### Known limitations

- bsonic is alpha: the API may change in 0.x minor versions.
- Free-threaded Python (3.14t, 3.15t) is beta: the test suite passes without the GIL, but it has
  seen less use, and uvloop's event loop crashed once on 3.15t as it closed
  ([#65](https://github.com/kalaspuff/bsonic/issues/65)).
- Batches don't settle an instance's earlier write whose outcome was unknown (they refuse an
  update that could then apply twice, until `refresh()`); a cancelled batch, or a cancelled
  `insert_many()` the driver split into several commands, is dropped where it is, and its
  instances don't remember it ([#38](https://github.com/kalaspuff/bsonic/issues/38)).
- A write whose task is cancelled after its native call finished, but before the task resumed, is
  applied without an `operation.cancelled` event (its model instance still remembers it)
  ([#52](https://github.com/kalaspuff/bsonic/issues/52)).
- The driver is built without MONGODB-AWS, GSSAPI (Kerberos) and Azure or GCP OIDC
  authentication, SOCKS5 proxies, password-protected client keys and zstd compression: connection
  strings that ask for them fail at first use with `ConfigurationError`, which says what to use
  instead. rustls refuses `tlsAllowInvalidHostnames` and `tlsDisableOCSPEndpointCheck`.
- No client-side field level encryption, queryable encryption or GridFS.
- The in-memory MongoDB refuses change streams, collations other than the simple one and `let`
  variables ([#44](https://github.com/kalaspuff/bsonic/issues/44) tracks them in pipelines),
  pipeline-style updates, `$lookup` with a pipeline, text, geospatial and wildcard indexes, and
  many aggregation stages and expression operators (the [testing
  guide](https://github.com/kalaspuff/bsonic/blob/main/docs/guides/testing.md) lists them).
  It accepts a few things a server refuses: `system.*` collection names and names that start with
  `.`, the read concerns `linearizable` and `snapshot` on a standalone topology, and results
  nested deeper than a server can return ([#66](https://github.com/kalaspuff/bsonic/issues/66)).
