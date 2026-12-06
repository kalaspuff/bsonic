---
name: bsonic-add-event-kind
description: Add an event kind to bsonic (emitted by the Rust core or by the Python layer), keeping the Rust and Python enums, levels and the generated events reference in sync. Use when a change needs a new event, log category or hook point for observability.
---

# Adding an event kind

1. **Choose the emitter.** Driver and core behaviour (pool, servers, retries, cancelled writes)
   → Rust. Python behaviour (client lifecycle, operations, transactions, hook failures) → Python.
2. **Rust kinds**: add a line to `event_kinds!` in `crates/bsonic-core/src/events.rs` with the
   variant, the dotted name, the default level and the description. Emit it from the core where
   the thing happens, building the fields inside the closure or check the kind is wanted, and add
   a Rust test.
3. **Python enum**: add the member to `EventKind` in `python/bsonic/events.py` at the same
   position as in Rust (core kinds first, in the same order: `scripts/check_consistency.py`
   compares them). A kind that only Python emits goes after the core kinds, with its level and
   description in `PYTHON_EVENT_KINDS`; emit it with `client.events.emit(kind, message, fields)`,
   which does nothing when no logger or hook wants the kind (`events.wants(kind)` guards fields
   that are costly to build).
4. **Fields** carry names, addresses, counts, codes and durations only: never document contents,
   filter or key values, or the server's error messages (they can quote values).
5. **Test** that the event is emitted: `bsonic.testing.capture_events(client, pattern)` on a
   `memory_client()` for kinds the in-memory MongoDB can cause, a test against a server (or a
   fail point) for the ones it cannot.
6. Run `uv run python scripts/generate_reference.py` (it rewrites `docs/reference/events.md`) and
   update the table of kinds in `docs/guides/observability.md` if its category is new. Then
   `make check`.
