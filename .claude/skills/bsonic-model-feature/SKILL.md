---
name: bsonic-model-feature
description: Change how bsonic models are declared, validated, encoded, decoded or persisted (fields and their options, types, codecs, ids, indexes, hooks, pydantic support, repository writes, batches, transactions). Use when a task touches models.py, attributes.py, _schema.py, _pydantic.py, repository.py, batch.py or the plan, decoder and encoder of crates/bsonic-py.
---

# Changing model behaviour

1. **Find the stage** of the pipeline (`docs/architecture.md`, "Models" and "Repositories"):
   declaration (`attributes.py`, `models.py`, `_pydantic.py`) → schema (`_schema.py`: the check
   of each field and the kind Rust stores it as) → plan (`crates/bsonic-py/src/plan.rs`,
   ADR 0010) → decoding and encoding (`decoder.rs`, `encoder.rs`) → write planning
   (`Repository._plan_*` and `_prepare_*`, which batches and transactions reuse) → failure
   explanation (`refusal()`, `duplicate()`).
2. **Keep native and pydantic models equal.** A field feature needs a `field()` option and an
   `Annotated` marker; test both (`tests/unit/test_models.py`, `tests/unit/test_pydantic.py`,
   `tests/integration/test_pydantic.py`).
3. **Keep the paths equal.** A write is planned once: change `_prepare_*`, not only the
   repository method, so that `BatchWriter` (`batch.py`) and transactions
   (`transactions.py`) send and explain it the same way; test the repository, batch and
   transaction forms.
4. **Stored formats are API.** A change to what is stored (a key, a type's encoding, the
   discriminator, epoch milliseconds) needs backward-compatible reading, an ADR and a changelog
   note: documents written by an older release stay readable.
5. **Values never become operators.** Anything a user may supply is checked with the field and
   compared with `$eq`; the encoder refuses keys starting with `$` or holding `.`.
6. **Rust changes**: nothing a forked child does may wait for a lock or a value another thread
   held or was making at `fork()` (`crate::once::{Cache, intern}` instead of PyO3's `PyOnceLock`
   and `intern!`; architecture invariant 9). No `unsafe` (ADR 0018).
7. **Typing**: field specifiers stay functions (`dataclass_transform`); pyright, mypy,
   pyrefly and ty differ, so pin what applications see in `tests/typecheck/check_models.py` and run
   `uv run python scripts/check_typing.py`. Overloading `Attr.__set__` breaks constructor typing
   in all of them.
8. **Speed**: decoding, encoding and the repositories' hot paths can move the numbers: measure
   with `scripts/benchmark.py` on a `--profile dist` wheel before and after (AGENTS.md).
9. Update `docs/guides/modeling.md` (or the relevant guide), `python/bsonic/AGENT_GUIDE.md`, then
   `make check`.
