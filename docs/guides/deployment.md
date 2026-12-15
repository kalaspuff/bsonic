# Deployment

What to decide before a bsonic application runs in production: how processes hold clients, the pool
and the timeouts, the connection string (TLS, SRV, Atlas), authentication, concerns, the limits of
documents, what to watch, and the checklist that ties them together.

The snippets show the body of an async function with the models of the page, and run on the
in-memory MongoDB in CI; the connection strings name hosts that do not exist.

<!-- check -->
```python
import logging
import os

import bsonic
from bsonic import Attr, field


class Account(bsonic.Model, collection="accounts"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(default="")
```

## Processes and clients

**One `bsonic.Client` per process**, created when the process starts serving and closed when it
stops. The client holds the connection pool and the monitoring of the deployment's servers; every
task, request and thread of the process shares it, so a second client in the same process only
doubles the connections.

<!-- check-setup
os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017/app")
-->
<!-- check -->
```python
async with bsonic.Client(os.environ["MONGODB_URI"], app_name="shop-api") as client:  # closed at the end
    await client.ping()  # fail at startup when the deployment cannot be reached
    bsonic.set_default_client(client)  # optional: model calls without a client use it
    try:
        ...  # serve
    finally:
        bsonic.set_default_client(None)  # before the client closes
```

Creating a client sends nothing: the first operation (or `await client.connect()`) parses the
connection string and looks up SRV records, and an operation (or `ping()`) waits up to
`server_selection_timeout` for a server: `connect()` itself does not wait, since servers are
contacted in the background.
An error in the connection string therefore shows at first use, not when `Client(...)` is called:
`ping()` at startup brings it forward, and fails the process before it takes traffic.
[Web applications](web-applications.md) shows the same in a FastAPI lifespan.

### Servers that fork

A process that forks (a pre-fork server, a worker pool) must not use a client its parent used:
the connections and the background tasks belong to the parent. bsonic enforces this: **a client
that the parent used before a fork (it made a call, or `async with client:` entered it), and a
cursor opened before it, refuse to work in the child** (`ShutdownError`), and the child creates
its own. A client connects on its first use, so one that the parent created and never used is not
refused: it connects in the child. Rely on that no further than a module-level client under
`gunicorn --preload`: one call in the parent (a check at import time) and every worker refuses it.
So:

- Create the client **after** the fork, in the hook that runs in each worker: the ASGI lifespan
  (it runs inside each worker, whichever server forks them), gunicorn's `post_fork`, a task queue's
  worker-start signal (Celery's `worker_process_init`), `multiprocessing`'s pool initializer.
- Do not create it in a module that the parent imports first (`gunicorn --preload`, an `app`
  object built at import), or at least never use it there: put it in the lifespan or in a function
  that the worker calls.
- Set `bsonic.set_default_client()` in the worker too, after the fork: a default set before it is
  the parent's client.
- The `ObjectId`s and the runtime of a child are fresh; the child needs nothing else from the
  parent.

### Threads, event loops and workers

One event loop per process runs the application's I/O, and the client is used from its tasks:
scale by processes (one per core) rather than by a client per thread. bsonic has no blocking API;
a synchronous program runs it in an event loop of its own (`asyncio.run()`).

The I/O itself runs on a thread of bsonic's, in Rust (`bsonic-worker`): one per process while the
GIL is enabled, which is what a command costs the least CPU with, and the number of CPUs (from 2 to
4) on free-threaded Python, where event loops on several threads run side by side.
`BSONIC_WORKER_THREADS=2` (or more), set before the first call, gives it more. They help a process
that has several CPUs to itself and keeps hundreds of small commands in flight: 200 `find_one()`
calls at a time ran 18 to 20% more per second with two workers than with one (on four CPUs that
the server shared, and with two event loops in two threads alike), each costing 3 to 9% more CPU.
They make no difference to large reads, and a command made alone then costs 6 to 10 µs more of
CPU. Processes that share the machine's cores, one per core, are limited by the CPU each command
takes, which one worker keeps the lowest.

### Models and their modules

A model is known to bsonic once its class exists, that is once its module was imported. The
[delete rules](modeling.md#delete-rules) of references are those of the models that exist: a
worker or a script that deletes authors without importing the module that declares
`Book.author = field(on_delete="cascade")` would delete them without it. `ensure_indexes()` without
models takes the models that exist too. Import the models' modules as each process starts, next to
creating its client:

<!-- check: types -->
```python
models = bsonic.import_models("myapp.models")  # a package: every module under it; returns the models
await client.ensure_indexes(*models)
```

`bsonic.import_models()` imports each module it is given, and every module and package under a
package (which its `__init__.py` may not import), and raises `ConfigurationError` for one that
defines no models.

## Pool size and timeouts

Each in-flight operation holds a connection for the time of its round trip. The pool is **per
server and per client**:

| Option | Default | Decide |
| --- | --- | --- |
| `max_pool_size` | 100 | Connections per server, per process. The deployment has a limit on all of them: `processes × max_pool_size × servers` must stay under it (a small Atlas tier allows a few hundred connections in all). Operations over the limit wait for a connection: it shows as `pending` and longer latencies in the metrics' pools, not as `pool.checkout_failed` (an unreachable server or a cleared pool) |
| `min_pool_size` | 0 | Connections kept open per server: raise it to have the first requests after a quiet period not pay for new connections (a few, not a hundred) |
| `max_idle_time` | none | Close connections idle this long: set it below the idle timeout of a load balancer or proxy in between, which drops idle connections silently |
| `connect_timeout` | 10 s | Establishing a connection, TLS included |
| `server_selection_timeout` | 30 s | How long an operation waits for a suitable server, such as a primary during a failover: a web request cannot wait 30 s, so 5 s or less (a failover takes seconds: writes during it wait for the new primary up to this) |
| `timeout` | none | The limit of every operation, waiting for a server and a connection included. Set one (5-30 s): without it, an operation waits for as long as the server does |
| `slow_operation_threshold` | off | Operations slower than this emit `operation.slow` |

<!-- check -->
```python
client = bsonic.Client(
    "mongodb://db-0.internal:27017,db-1.internal:27017,db-2.internal:27017/app?replicaSet=rs0",
    app_name="shop-api",  # shows in the server's logs, currentOp and profiler: tell services apart
    max_pool_size=20,  # 8 processes x 20 x 3 servers = 480 connections at most
    min_pool_size=2,
    max_idle_time=300,
    server_selection_timeout=5,
    timeout=10,
    slow_operation_threshold=0.5,
)
```

A rule for `max_pool_size`: the number of operations one process runs at the same time (its
concurrent requests × the operations each runs in parallel), not its number of requests. A pool
that is too large shows as connection limits on the server; one that is too small as a pool's `pending`
(`client.metrics()`) and as operations that wait.

**What a timeout does to a write.** `timeout` that expires after a write was sent raises
`WriteOutcomeUnknownError`, since the write may have been applied; one that expires while waiting
for a server or a connection raises `OperationTimeoutError`, and nothing was sent. Design retries
for both: [Errors and retries](errors-and-retries.md#time-limits). Queries also take a per-call
limit (`query.timeout(seconds)`), which is the server's `maxTimeMS`.

## Connection strings: TLS, SRV and Atlas

bsonic reads [MongoDB's connection string format](https://www.mongodb.com/docs/manual/reference/connection-string/);
a keyword given to `Client(...)` overrides what the string says.

- **TLS** is on with `tls=true`, and with `mongodb+srv://` unless the string says `tls=false`.
  `tlsCAFile` names a private authority, `tlsCertificateKeyFile` a client certificate (X.509). The
  certificate of the server is checked; `tlsInsecure=true` and `tlsAllowInvalidCertificates=true`
  turn the check off, which only a test deployment should do. A client key protected by a password
  (`tlsCertificateKeyFilePassword`) is not supported: decrypt it into the secret store.
- **SRV** (`mongodb+srv://cluster0.example.mongodb.net/app`) finds the hosts and the options of the
  deployment in DNS (at first use: the process needs DNS access), and makes the connection secure.
  Use it for Atlas and any deployment that publishes it; the hosts can change without a change of
  the string.
- **Atlas.** Copy the SRV string of the cluster, name the database in its path (`/app`; models then
  need no `default_database`), allow the addresses your application runs from in the cluster's
  network access list (a connection that cannot be made shows as `ServerSelectionError` naming
  each host and why, which for a closed list says the connection timed out or was reset), and use a
  database user of the application with only the roles it needs. `retryWrites=true&w=majority`,
  which Atlas's strings carry, are the defaults here too.
- **Credentials** in the string must be percent-encoded (`@` and `/` in a password break it): give
  them as keywords instead (`Client(uri, username=..., password=...)`), which need no encoding (name
  the database that holds the user with `auth_source=`, or `authSource=` in the string, when it is
  not `admin`: a user in the string's `app` database is looked up in `admin` otherwise,
  or in `$external` for `authMechanism=PLAIN`; the string's `authMechanism` and
  `authMechanismProperties` apply to keyword credentials too), and
  the password stays out of `repr()`, messages and events. Read them from the environment or a
  secret store, never from the repository; connection strings with passwords go in no log line.
- **`appName`** (or `app_name=`): at most 128 bytes; one per service.
- Several environments sharing a deployment stay apart with `Client(collection_prefix="staging_")`
  or a database each.

## Authentication

| Mechanism | Supported | Notes |
| --- | --- | --- |
| SCRAM-SHA-256, SCRAM-SHA-1 | yes | The default of `username` and `password`; negotiated with the server; on MongoDB 9.0, a user of a database other than `admin` whose credentials are SCRAM-SHA-1 alone needs `authMechanism=SCRAM-SHA-1` in the string, also for `username=` (its error says so) |
| MONGODB-X509 | yes | `authMechanism=MONGODB-X509` with `tlsCertificateKeyFile`, and no user: the server takes it from the certificate's subject; a user named in the string or as `username=` is refused (see below) |
| PLAIN (LDAP) | yes | `authMechanism=PLAIN`, over TLS |
| MONGODB-OIDC | on Kubernetes | `authMechanismProperties=ENVIRONMENT:k8s`; Azure and GCP environments are refused |
| MONGODB-AWS | no | The build has no AWS authentication |
| GSSAPI (Kerberos) | no | The build has no Kerberos |

What the build lacks fails at first use with a `ConfigurationError` that says what to use instead,
for example `authMechanism=MONGODB-AWS is not supported (bsonic is built without AWS
authentication): use SCRAM-SHA-256 or MONGODB-X509`: not at the first request of a customer, but at
the startup `ping()`. The same goes for SOCKS5 proxies (`proxyHost`...), `zstd` compression
(`compressors=snappy` or `zlib` work), and `tlsAllowInvalidHostnames` (bsonic always checks that the
certificate names the host). So does MONGODB-X509 with a user named, in the string or as
`username=`, even the certificate's own subject: the MongoDB driver bsonic is built on sends the
user in a field the server refuses, so each connection would fail to authenticate; leave the user
out, and the server authenticates the client as the subject of its certificate (a user of
`$external` of that name). Wrong credentials raise
`AuthenticationError`. A deployment that only offers an unsupported mechanism (Atlas IAM users, a
Kerberos realm) needs a database user of another kind for the application: see the
[configuration reference](../reference/configuration.md).

## Read and write concerns in production

The defaults suit most applications: writes are acknowledged by a **majority** of a replica set's
members, reads come from the primary at read concern `local`. What to decide
([Read preference and concerns](read-preference-and-concerns.md)):

- **Keep `w="majority"`** for data that must survive a failover: a write acknowledged by fewer
  members can be rolled back when the primary fails. `w=1` is faster and loses such writes; `w=0`
  does not exist in bsonic (every write reports its outcome). `journal=True` waits for the disk.
- **A write concern timeout** (`WriteConcern(w="majority", timeout=5)`) turns a write that cannot be
  acknowledged (a member down) into a `WriteConcernError` after the wait: the write **stays applied**;
  do not send it again.
- **Secondary reads** (`read_preference="secondaryPreferred"`) take load off the primary for data
  that may be seconds old (reports, search pages), never for a read that follows the user's own
  write, unless a causally consistent [session](transactions-and-sessions.md#sessions) carries it.
  Set it on the repository (`client.model(Report).with_options(read_preference=...)`), not for the
  whole client.
- `read_concern="majority"` returns only data that cannot be rolled back, which a decision that
  must not act on lost writes needs; `"snapshot"` is for transactions and snapshot sessions.
- A standalone server (development) has none of this: transactions, snapshot reads and change
  streams raise `UnsupportedTopologyError`. Develop on a single-node replica set to meet
  production's rules.

## Limits to design for

- **A document is at most 16 MiB**, nested at most 100 levels deep: bsonic and the server refuse
  more with a `DocumentTooLargeError` (a `ValidationError`): an application that takes user
  content catches it and answers 413, or moves the value to object storage and keeps a reference.
  Do not let one document grow without a bound: an array of every event of a user, every comment
  of a thread, will reach it. Keep unbounded things in documents of their own, with a reference
  (`user_id`), and bound what must stay embedded (`field(max_length=...)`, which is checked on
  assignment and in update actions).
- **A collection has at most 64 indexes**, checked when a model's class is created; every index
  costs every write: declare what queries use ([Modeling](modeling.md#indexes)).
- **Results are read in batches**: `all()` reads every document into memory, so use it for
  bounded results; page the rest ([Web applications](web-applications.md#paging)) or
  stream with `async for`. Reads that need a few fields read only those (`only()`, `project()`).
- **A `distinct()` reply is one document**, so its values must fit in 16 MiB: group larger sets in
  an aggregation.
- **`skip()` is linear**: the server walks the skipped documents.
- **A sort without an index** is done in the server's memory, which has a limit: declare an index
  for the sorts your queries use (`bsonic.Index(...)`).
- **Transactions** are limited in time (60 s by default on the server) and in size: keep them short
  and few ([Transactions and sessions](transactions-and-sessions.md)).
- **A change stream** is a cursor that stays open: close it when done, and store its resume token
  where the process that restarts can read it ([Change streams](change-streams.md)).

### Indexes as a deployment step

Create the indexes as a deployment step, before the new code serves. From a shell, it is one line:
`bsonic ensure-indexes` (or `python -m bsonic ensure-indexes`) imports the modules it is given, as
[`bsonic.import_models()`](#models-and-their-modules) does, and creates the indexes their models
declare that are missing:

```sh
bsonic ensure-indexes myapp.models --plan   # what would change: exit status 1 when something would
bsonic ensure-indexes myapp.models          # create what is missing; --modify changes a TTL in place
```

It takes the connection string from `--uri` or from the `MONGODB_URI` environment variable (which
keeps credentials out of the process list and the shell's history), runs in the application's
directory so that its modules import, and prints the password of the connection string nowhere.
One line per index goes to standard output, and a summary to standard error. Its exit status is 0
when the indexes are in sync (or were created), 1 when something differs (`--plan` found something
to do, `--verify` a missing index, or an index exists with other keys or options), and 2 when it
could not run (a module that does not import, a server it cannot reach). Every option is in the
[reference](../reference/configuration.md#the-bsonic-command).

In Python, `await client.ensure_indexes(Account)` does the same: it creates what is missing, adopts
the equal indexes that exist under other names, and **drops nothing**; it raises
`IndexConflictError` before changing anything when an index of the same name differs.
`plan_indexes()` reports what it would do:

<!-- check -->
```python
async def migrate(client: bsonic.Client) -> None:  # a command of the release, run once per deploy
    plan = await client.plan_indexes(Account)  # what would change, without changing it
    print(plan)
    await client.ensure_indexes(Account)


await migrate(client)
```

Nothing creates indexes as a side effect, so a forgotten step leaves `field(unique=True)` silently
unenforced. Make the application's start-up (or its readiness check) assert that the step ran:
`await client.verify_indexes(module="myapp.models")` (or `bsonic ensure-indexes myapp.models
--verify` from a shell) does what `plan_indexes()` does and raises `MissingIndexError`, naming each
model and index, when a unique or TTL index is missing (or a TTL differs); `strict=True` demands
every declared index. It changes nothing and returns the report, and it raises
`ConfigurationError` when it finds no model to check (a module that is not imported, or
misspelled), so that it cannot pass without checking anything.

A check that refuses to start catches two classes: `MissingIndexError` (a `ConfigurationError`:
the step did not run) and `IndexConflictError` (a `ServerError`: an index exists with other keys or
options than declared, which the step refuses to change). Their only common base is `BsonicError`,
which every error of bsonic shares, so name both:

<!-- check -->
```python
import logging


async def ready(client: bsonic.Client) -> bool:  # a start-up or readiness check
    try:
        await client.verify_indexes(Account)
    except (bsonic.MissingIndexError, bsonic.IndexConflictError) as error:
        logging.getLogger("myapp").error("the indexes are not as the models declare: %s", error)
        return False  # run `bsonic ensure-indexes myapp.models`, then start again
    return True


assert await ready(client)
```

A process that creates indexes at startup from every worker works (creating the same index
twice is harmless), and builds a big collection's index while the application serves traffic: for
large collections build the index in the deployment step, and deploy the code that needs it after.

## Observability

bsonic reports what it does in ways that cost nothing until you use them ([Observability](observability.md)):

<!-- check -->
```python
logging.getLogger("bsonic").setLevel(logging.INFO)  # operation.failed, operation.slow, server.changed...


@client.on("operation.slow")
def slow(event: bsonic.Event) -> None:
    logging.getLogger("app").warning("%s %s", event.message, event.fields)  # no document values in fields


@client.on("server.changed")
def server_changed(event: bsonic.Event) -> None:
    logging.getLogger("app").info("deployment: %s", event.message)  # a new primary, a member that left


snapshot = client.metrics()  # counters kept in Rust: calls, errors, retries and latency per operation
pools = {pool.address: (pool.connections, pool.in_use, pool.pending) for pool in snapshot.pools}
```

- **Logging**: events go to the `bsonic.*` loggers once the application configures logging;
  `LoggingConfig` sets levels and fields per kind. Events carry operation names, namespaces,
  addresses, counts and codes: never documents, filters or credentials.
- **OpenTelemetry**: `pip install 'bsonic[otel]'` and an SDK configured as for everything else:
  spans per operation and connection-pool and operation metrics, with nothing to pass.
- **Per request**: `bsonic.collect()` returns the calls a request made, their time and documents,
  for a log line or a header of the response.
- **Health checks**: `await client.ping()` answers whether a server is selectable. A liveness probe
  should not depend on it (a database outage then restarts every pod); a readiness probe can.
- **What to alert on**: `server.changed` to `Unknown` (a member unreachable), rising `retries`, a pool's
  `pending`, `operation.slow`, `ServerSelectionError` and `WriteOutcomeUnknownError` counts.

## Production checklist

- [ ] One client per process, created after any fork, in the application's start-up; closed (and the
      default client cleared) at shutdown.
- [ ] `ping()` at startup, so that a bad connection string, unsupported mechanism or blocked network
      fails the deploy and not the first request.
- [ ] `app_name`, `server_selection_timeout` (seconds) and `timeout` set; `max_pool_size` chosen
      against the deployment's connection limit and the number of processes.
- [ ] TLS on (`mongodb+srv://`, or `tls=true`), credentials from a secret store as keywords,
      a database user with only the roles the application needs.
- [ ] Indexes created by a deployment step (`bsonic ensure-indexes myapp.models`, or
      `ensure_indexes()`), unique fields included, before the code that relies on them serves; `verify_indexes()` at start-up or in the readiness check, so
      that a skipped step, or a deployment against another database, fails loudly.
- [ ] The models' modules imported as each process starts (`bsonic.import_models()`), so that every
      delete applies the delete rules of references and `ensure_indexes()` sees every model.
- [ ] Write concern `majority` (the default) for data that must not be lost; reads from the primary
      unless data may be stale.
- [ ] Handlers map `UniqueConstraintError`, `VersionConflictError`, `ValidationError`,
      `ServerSelectionError` and `WriteOutcomeUnknownError` to responses, and retries are chosen per
      operation ([Errors and retries](errors-and-retries.md)).
- [ ] Documents have bounded arrays; lists have a limit or pages; no `all()` of unbounded results.
- [ ] Logging configured, `operation.slow` and `server.changed` watched, metrics exported.
- [ ] Tests run on `bsonic.testing.memory_client()` and, for what it refuses
      ([Testing](testing.md#what-it-refuses)), against a server of the version you run.
- [ ] A backup and restore of the deployment that someone has tried.
