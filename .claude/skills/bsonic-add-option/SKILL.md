---
name: bsonic-add-option
description: Add or change a configuration option of bsonic (a Client parameter, a setting of Telemetry, LoggingConfig or the testing helpers, a field option, an index option) across Python, the Rust configuration and the docs. Use when a task introduces, renames or changes the default of any option.
---

# Adding an option

1. **Python surface.**
   - Client option: a parameter of `Client.__init__` (`python/bsonic/client.py`) with an entry in
     the class docstring's `Args:`, validation that raises `TypeError` or `ValueError` saying
     what is allowed (`bsonic._utils.seconds` and `count` check durations and counts), kept on
     the client.
   - Settings object (`Telemetry`, `LoggingConfig`, concerns): a field of the frozen dataclass
     with its validation in `__post_init__`.
   - Field option: see "New field option" in `AGENTS.md` (`attributes.py`, `_schema.py`, the
     plan). Index option: "New index option" there.
2. **Rust configuration**, only when the core needs it: a field of `ClientConfig` in
   `crates/bsonic-core/src/config.rs` (`#[serde(default)]`; `deny_unknown_fields` stays), its
   check in `validate`, and the entry of the `self._config` dict that `Client.__init__` builds
   (checked by `_core.validate_config`). Most keys are the parameter's name, durations are float
   seconds, and some differ (`event_buffer` is `event_capacity` in the core). A connection string
   option belongs to the driver
   ([ADR 0002](../../../docs/adr/0002-official-driver-transport.md)): check how the client
   passes or refuses it before adding a parameter for it.
3. **Stub**: if the binding's signature changed, `python/bsonic/_core.pyi` too (CI compares names
   and methods).
4. **Tests**: validation errors and the mapping in `tests/unit/test_client.py`, the behaviour on
   the in-memory MongoDB and (when it concerns the server) in `tests/integration`, and the
   typing suite (`tests/typecheck`) for a typed parameter.
5. **Docs**: a row in `docs/reference/configuration.md` (`scripts/check_consistency.py` fails
   when a parameter is missing there or listed but not in the code), the guide that explains it,
   and the usage guide's configuration section when applications should know it.
6. `make check`.
