# 0001: Rust core for protocol, timing and I/O; Python for models and application objects

Status: Accepted

## Context

bsonic must be fast and robust (connection pooling, server selection, retryable reads and
writes, timeouts, BSON encoding and decoding of large result sets) yet feel native to Python
developers, whose data are typed classes (native or pydantic), whose hooks are `async def`
functions and who instrument their services with OpenTelemetry. dynamoxy, the typed async
DynamoDB ORM it is modelled on, splits the work the same way, and someone who has used it should
feel at home in bsonic.

## Decision

* `bsonic-core` owns everything that needs no Python objects: the MongoDB transport, errors and
  their classification, timing, events and metrics. It has no PyO3 dependency.
* `bsonic-py` is a thin binding: conversions between Python objects and BSON, the asyncio
  bridge, the exception tree.
* Python owns modeling (fields, pydantic, validation), queries built from typed paths, hooks,
  logging and OpenTelemetry.

## Consequences

* The Python API stays idiomatic and fully typed; user code never touches Rust types.
* Every core feature needs a Python surface (`_core.pyi`, wrappers, docs);
  `scripts/check_consistency.py` verifies the stub against the native module.
* The core never calls into Python from its threads.
* Domain logic that needs model knowledge lives in Python, so the Rust core stays a
  general-purpose MongoDB client.
