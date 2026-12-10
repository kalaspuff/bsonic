---
name: bsonic-usage-docs
description: Write or review the documents that show how to use bsonic (guides, examples, the usage guide, the skill for applications, llms.txt) so they follow the library's recommended patterns and stay checked. Use when editing docs/guides, examples/, python/bsonic/AGENT_GUIDE.md, skills/bsonic/SKILL.md or llms.txt, or when answering how to use bsonic.
---

# Writing about using bsonic

1. `python/bsonic/AGENT_GUIDE.md` is the canonical usage reference and ships in the wheel
   (`bsonic guide usage`); so do the guides, the reference, `skills/bsonic/SKILL.md`, `llms.txt` and
   `docs/index.md`, copied at build time with their links between pages rewritten to `bsonic guide
   <page>#<section>` (ADR 0044: `bsonic guide --list` lists them, `scripts/stage_docs.py` stages them,
   `scripts/check_consistency.py` checks every link and anchor). Link guides to each other with
   relative links, as GitHub follows them; in the usage guide, name a page as `` `bsonic guide
   <page>` `` (a code span on one line). Keep them and the examples consistent with each other.
2. **Show**: one shared client (`async with`), models in repositories, the write that states the
   intent (`create`, `save`, `update` with actions, `put`), unique fields and versions,
   transactions only for invariants across documents, keyset pages, `bsonic.testing` or the
   pytest plugin in tests, values from users through typed paths.
3. **Avoid**: `skip()` paging on request paths, read-modify-write without a version, a client
   per request, user input in raw filters or pipelines (`$eq` and `$literal` otherwise), logging
   documents, `time.sleep` in async code, fixtures that "make sure the collection exists".
4. **Guide code is run.** A block a reader may run gets `<!-- check -->` on the line before it,
   and what it needs that the reader does not a `<!-- check-setup ... -->` comment;
   `uv run python scripts/check_guides.py [PAGE...]` runs and type-checks the marked blocks on the
   in-memory MongoDB (`--server` runs the ones that need a server). Options after a colon:
   `alone`, `script`, `raises TypeError`, `types`, `server`, `strict` (pyright's strict mode and
   `mypy --strict`, with `script` or `alone`: for recipes that strict projects copy), `continues`
   (joins the program of the last `alone` block before it). Names defined in a block are not
   visible to classes of a later block, and imports come only from checked blocks. Leave a block
   unmarked only when it needs what the checks cannot have (FastAPI, an exporter), and say so in
   the pull request.
5. **Examples** (`examples/*.py`) expose `async def main(client=None, database=...)`, return
   something that has an entry in `EXPECTED` of `tests/integration/test_examples.py`, and are
   listed in `examples/README.md` (checked by `scripts/check_consistency.py`).
6. The code blocks of the usage guide are formatted like the code of the repository; keep them
   valid Python. After editing it, `scripts/check_guides.py` checks that it ships and runs.
7. Never name another MongoDB ODM in a guide or an example; the migration guide speaks of "another
   ODM" and of the drivers.
