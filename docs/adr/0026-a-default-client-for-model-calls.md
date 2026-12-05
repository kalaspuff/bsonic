# 0026: A default client for model calls: `bsonic.use(client)` and `bsonic.set_default_client(client)`

Status: Accepted (amends [0014](0014-repositories.md) and [0024](0024-model-aggregations.md), and
the [API design](../design/api.md)'s sections 5.1, 6.5 and 16)

## Context

`Model.create`, `Model.get`, `Model.find`, `Model.aggregate` and `instance.create` take the client
(or a session) first and positional-only ([ADR 0014](0014-repositories.md)), and instances that no
repository read or wrote refuse their methods with `RuntimeError`. The API design left a default
client out on purpose (section 16: "A client held by the model class, or taken from a context
variable"), following dynamoxy's ADRs 0017 and 0018, which rejected one "not now": a write would
go to whichever client the context holds, and the lifespan of an ASGI application runs in a task
whose context never reaches request handlers. The client stayed positional-only so that a later
version could make it optional without changing any call.

Most applications have one client per process and pass it to every model call. Code ported from
ORMs with one global connection has hundreds of model calls and no client at hand. The maintainer
decided (2026-12-05) to offer both a scoped default and a process-wide one, while a client
passed explicitly still wins. dynamoxy gets the same feature with the same names and rules
([dynamoxy#264](https://github.com/kalaspuff/dynamoxy/pull/264), its ADR 0029), so that the two
libraries keep one model API. This ADR follows it, and says where bsonic differs and why.

## Decision

* `bsonic.use(client)` returns a context manager (`with bsonic.use(client) as client:`) that sets
  a `contextvars.ContextVar` and resets it with its token on exit. Scopes nest (the innermost
  wins), concurrent tasks do not see each other's, and tasks created inside a scope keep it, as
  asyncio copies the context into a new task. A thread sees it only when it runs in a copy of the
  context: `asyncio.to_thread` copies it, and so does `threading.Thread` where
  `sys.flags.thread_inherit_context` is set (the default of free-threaded builds of Python 3.14
  and later; other builds start threads in an empty context). It is a plain `with`, which works
  in `async` code, and not a decorator: `contextlib`'s decorator form would wrap a coroutine
  function's call, not its run. A scope object is entered once at a time; each `use()` call makes
  a new one.
* `use()` takes a `bsonic.Client`, not a `bsonic.Session`, and not `None`: no scope can hide the
  process-wide default. A session is still passed to each call that runs in it
  (`Account.get(session, id)`); a session scope (calls without a client joining the session of
  the current `run_transaction`) may come later, as its own decision: it changes what a call
  without a client means inside a transaction, which retries.
* `bsonic.set_default_client(client)` sets the process-wide default, and
  `set_default_client(None)` clears it. It is one module-level reference (`_default` in
  `client.py`), which an assignment replaces atomically, also on free-threaded Python. **This is
  the one piece of global mutable state bsonic keeps on purpose**: AGENTS.md otherwise forbids
  global mutable state in Python modules, and this one exists because a web framework's lifespan
  cannot reach request handlers through a context variable. Nothing sets it implicitly (neither
  `Client()` nor `async with client`).
* Every model call that takes a client resolves it in this order: the client (or session) passed
  explicitly; else the innermost `use()` scope of the current context; else the process-wide
  default; else `TypeError` before any I/O, with a message that names both ways, for example
  ``User.get() needs a client: pass one (`await User.get(client, id)`), or set one with
  `with bsonic.use(client):` or `bsonic.set_default_client(client)` ``.
* The calls are `Model.create`, `Model.get`, `Model.find`, `Model.aggregate` and
  `instance.create()`, on `Model` and `PydanticModel`. The client stays first and
  positional-only, and becomes optional. A call takes its first positional argument for the
  client when `isinstance(arg, (bsonic.Client, bsonic.Session))`; an id, a condition or a raw
  pipeline never is one. Where bsonic's calls differ from dynamoxy's:
  * `get` takes one id (dynamoxy's takes key values): of two positional arguments the first is
    the client, and one alone is the id, so `User.get(user_id)` and `User.get(client, user_id)`
    cannot be confused, and `User.get(None)` reads the id `None`. `User.get(client)` (no id) is
    refused with `TypeError`.
  * `find` takes its conditions positionally: a first argument that is neither a client, a
    session nor a condition (`None` included) is refused with `TypeError` naming the client, as
    before, so `User.find(None, ...)` does not fall back on a default.
  * `aggregate` takes a raw pipeline positionally (`User.aggregate(bsonic.raw_pipeline([...]))`)
    or as `pipeline=`; `None` or anything else first is refused, as before.
  * `create` and `instance.create` take no other positional argument, so anything else first
    (`None` included) is refused, as before.
* The methods of an instance no repository read or wrote (constructed, `from_document()`,
  `copy()`, unpickled, and model results of an aggregation) use the current client where they
  raised `RuntimeError` before: `save()`, `update()`, `increment()`, `decrement()`, `add()`,
  `delete()` and `refresh()` behave exactly as `client.model(Model).<method>(instance)` does,
  which binds the instance. Each does what the repository does with an instance it never read
  (`save` creates, `delete` deletes by id, `refresh` reads by id, `update` updates by id). Without
  a current client they still raise `RuntimeError`, whose message now names `bsonic.use` and
  `set_default_client` too.
* An instance read or written through the default client is bound to it like any other: its later
  writes go to that client, also outside the scope and after the default changes.
* `bsonic.current_client()` returns the client a call without one would use, and raises
  `RuntimeError` when there is none. It is for what is not a model call: transactions, sessions,
  batch writers, change streams and the dict-level API keep taking their client from the code
  (`bsonic.current_client().transaction()`).
* Unchanged: `client.model(Model)`, repository subclasses (`UserRepository(client)`, explicit by
  design), and the client's own APIs.
* Type checkers see overloads with and without the client, with the same result types:
  `User.get(user_id)` and `User.get(client, user_id)` are both `User | None`, `User.find(...)` and
  `User.find(client, ...)` both `Query[User]`, `User.aggregate()` and `User.aggregate(client)`
  both `Aggregation[dict[str, Any]]`. `create` keeps `cls: Callable[P, M]` in both forms, so the
  field values are checked with or without a client; without field values, `Model.create()`
  type-checks as `instance.create()` and fails at run time, before any I/O, when the model has
  required fields. pyright, mypy and pyrefly agree (`tests/typecheck`).

## Alternatives considered

* **Only a scope** (`use()`): web applications create their client in the lifespan, whose
  context does not reach request handlers (dynamoxy#264 verified this with Starlette under
  Uvicorn), so they would need a middleware for every request. The process-wide default is the
  plain way for them, and the scope stays for tests and code that runs against several clients.
* **Only a process-wide default**: tests that run concurrently in one event loop, or code that
  serves several deployments, need defaults that do not leak between tasks.
* **A client bound to the model class** (`User.bind(client)`): models hold no client (design
  principle 4), so that one model works with several deployments; a default only fills in a
  missing argument and never overrides one.
* **`use()` as an `async with` or a decorator**: setting a context variable is synchronous, and a
  decorator on a coroutine function would set the variable while it creates the coroutine, not
  while it runs.
* **Another name than `use`**, since bsonic's `client.use(middleware)` adds middleware: dynamoxy's
  name keeps one model API across the two libraries, and the two never meet in one call
  (`bsonic.use` is a module function that takes a client, `client.use` a method that takes a
  function).

## Consequences

* `with bsonic.use(client): await User.get(user_id)`, or `bsonic.set_default_client(client)` in
  a lifespan, removes the client from model calls; code that passes it is unchanged, and the
  explicit form stays first in reference docs.
* A write without a client goes to the client the context or the process holds. Applications with
  several deployments keep passing clients, and the error for a missing client names both ways to
  set one. Inside `client.run_transaction(function)`, a model call without a client is not in the
  transaction: pass the session.
* An explicit-client call costs one `isinstance` check, as before (the classmethods checked the
  client's type already, and now import the classes once rather than on each call). Measured on
  the in-memory MongoDB with a `maturin develop --release` build, three runs alternating with
  `main`, the median of 7 rounds of 20,000 calls each: building `User.find(client, cond)` takes
  2.65-2.86 µs (2.84-3.01 µs on `main`), and `User.get(client, id)` 69.1-69.3 µs (69.7-70.0 µs),
  most of it the in-memory round trip. Without a client the same calls take 2.72-2.86 µs and
  69.7-73.1 µs, through a scope or the process-wide default: a context variable lookup, under
  0.1 µs.
* A default client closed by the application makes calls without a client raise
  `ShutdownError`; clear the default where the client is closed. After `fork()`, a default set
  before it is a client created before the fork, which the child must not use: set it in each
  worker after the fork, like the client itself.
