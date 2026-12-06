# 0035: An opt-in pytest plugin and a registry of declared models

Status: Accepted

## Context

A study of a backend moving to bsonic found 236 database tests running one at a time against a
dockerized replica set, each with a database made by hand, indexes reset per test, and a count on
every model "to make sure the collection exists" because its indexes were created lazily. The
in-memory MongoDB ([ADR 0019](0019-in-memory-mongodb.md)) and the default client
([ADR 0026](0026-a-default-client-for-model-calls.md)) make all of that unnecessary, but every
application still wrote the same fixtures, and listed its models by hand in `ensure_indexes()`.
dynamoxy has no plugin: its guide shows fixtures to copy.

## Decision

* **`bsonic.testing.pytest` is a plugin that an application enables**
  (`pytest_plugins = ["bsonic.testing.pytest"]` or `-p`). bsonic registers no `pytest11` entry
  point, so nothing loads in a project that merely installs it, and pytest is not a dependency:
  the module imports it, and `bsonic.testing` does not import the module. `bsonic.testing` became
  a package for it; its names are where they were.
* **The fixtures are synchronous.** `bsonic_client` creates the client when the test starts and
  closes it after (and, on a server, drops the test's database), running those awaits on an event
  loop of its own (a thread when one is running), never `asyncio.run()`, which would clear the
  current loop an async plugin set. A `Client` works from any loop, so one plugin serves
  pytest-asyncio in both modes, anyio and no async plugin, with no decorator to choose and nothing
  to import; a `ContextVar` set by a sync fixture reaches the tests of both plugins. The price is
  that the setup and teardown awaits run on another loop than the test's.
* **Names and options**: the fixtures are `bsonic_client`, `bsonic_use`, `bsonic_store` and
  `bsonic_client_options` (prefixed, so that they never collide with an application's `client`);
  the options are `bsonic_use`, `bsonic_index_modules`, `bsonic_server_version`,
  `bsonic_topology` and `--bsonic-uri` (`BSONIC_TEST_URI`, the variable bsonic's own suite uses),
  each on the command line or in the configuration, except the URI, which may hold credentials.
  Nothing is ensured, and no test runs inside `bsonic.use()`, until the application asks.
* **One client, memory or server.** Without a connection string the client is an in-memory
  MongoDB of the test's own; with one it is a client of that server whose default database is
  unique to the test and dropped after it. `@pytest.mark.bsonic_server("reason")` skips what needs
  a server.
* **`bsonic.declared_models()` is the registry**: the concrete models (native and pydantic) found
  by walking the subclasses of `Model` and `PydanticModel`, with no list of its own to keep in
  sync, in definition order; `module=` limits it to a module and its submodules. `ensure_indexes()`
  and `plan_indexes()` take it when given no models (and `module=`). Models defined inside
  functions are left out (`local=True` adds them): a test that defines a model with an invalid or
  conflicting index would otherwise break the `ensure_indexes()` of every later test.

## Consequences

* A test suite needs one line in `conftest.py` and two options, and no fixture for clients,
  databases or indexes.
* The registry forgets a class only once the garbage collector frees it, which may be well after
  the function that defined it returned. (When this was decided, no model class was ever freed:
  bsonic's native description of a model's fields, `DocumentPlan`, held its class without telling
  the collector, issue #98. Plans have shown the collector what they hold since #98 was fixed.)
  Excluding models defined in functions keeps them out of the registry's answer either way.
* The plugin's own tests run it with pytester (in memory, on a server, under pytest-asyncio, anyio
  and xdist).
